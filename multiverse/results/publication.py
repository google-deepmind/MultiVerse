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

"""Private staging and atomic publication for one evaluation task."""

from __future__ import annotations

import dataclasses
import json
import os
import re
import shutil
import stat
import threading
import uuid

from tqdm import tqdm

from multiverse.credentials.views import CredentialSnapshot
from multiverse.exceptions import EvaluationDisposition
from multiverse.harnesses.openclaw.attestation import validate_stored_attestation
from multiverse.harnesses.openclaw.projection import projection_contract
from multiverse.harnesses.openclaw.projection import side_effect_inventory_digest
from multiverse.results.contamination_canary import CONTAMINATION_CANARY_FIELD
from multiverse.results.inference_identity import get_inference_identity
from multiverse.results.inference_identity import get_scoring_identity
from multiverse.results.inference_identity import SCORING_IDENTITY_FIELD
from multiverse.results.persistence import atomic_write_json
from multiverse.results.scoring_failure import parse_scoring_failure_marker
from multiverse.results.scoring_failure import PUBLISHED_INFERENCE_ONLY_STATUS
from multiverse.results.state import classify_result_state
from multiverse.tool_server.filesystem import FILESYSTEM_PRODUCERS
from multiverse.utils.secure_output import redact_credential_text
from multiverse.verification.score_outputs import DIMENSION_ERROR
from multiverse.verification.score_outputs import DIMENSION_NOT_APPLICABLE
from multiverse.verification.score_outputs import VERIFIER_DIMENSION_STATUS
from multiverse.verification.score_outputs import VERIFIER_DIMS
from multiverse.verification.score_outputs import VERIFIER_MARKER
from multiverse.verification.scoring import validate_scoring_stamp

_TEARDOWN_FAILURE_LOCK = threading.Lock()
_TEARDOWN_FAILURE_DETAILS: dict[str, str] = {}
_TEARDOWN_FAILURE_MARKER = ".multiverse-teardown-failed"
_CURATOR_FAILURE_LOCK = threading.Lock()
_CURATOR_FAILURE_DETAILS: dict[str, str] = {}
_CURATOR_FAILURE_MARKER = ".multiverse-curator-failed"
_MAX_DIAGNOSTIC_BYTES = 2048
_DIAGNOSTIC_NAME = re.compile(r"[^A-Za-z0-9._-]+")


def _absolute(path: str | os.PathLike[str], field: str) -> str:
  raw = os.fspath(path)
  if not raw:
    raise ValueError(f"publication {field} must not be empty")
  return os.path.abspath(raw)


def _within(parent: str, child: str) -> bool:
  return os.path.commonpath((parent, child)) == parent


@dataclasses.dataclass(frozen=True)
class PublicationPlan:
  """Exact private staging paths and the one intended public result path."""

  stage_dir: str
  stage_results_dir: str
  stage_log_dir: str
  stage_result_path: str
  final_result_path: str

  def __post_init__(self) -> None:
    for field in dataclasses.fields(self):
      object.__setattr__(
          self,
          field.name,
          _absolute(getattr(self, field.name), field.name),
      )

    if not _within(self.stage_dir, self.stage_results_dir):
      raise ValueError("publication results directory escaped its stage")
    if not _within(self.stage_dir, self.stage_log_dir):
      raise ValueError("publication log directory escaped its stage")
    if not _within(self.stage_results_dir, self.stage_result_path):
      raise ValueError("publication result escaped its results directory")
    if _within(self.stage_dir, self.final_result_path):
      raise ValueError("public result path must be outside private staging")


def copy_result_into_staging(source: str, destination: str) -> None:
  """Copy one exact prior result without following a replaceable symlink."""
  flags = os.O_RDONLY
  if hasattr(os, "O_NOFOLLOW"):
    flags |= os.O_NOFOLLOW
  source_descriptor = os.open(source, flags)
  temporary = destination + f".tmp.{uuid.uuid4().hex}"
  try:
    source_stat = os.fstat(source_descriptor)
    if not stat.S_ISREG(source_stat.st_mode):
      raise RuntimeError("source result is not a regular file")
    os.makedirs(os.path.dirname(destination), mode=0o700, exist_ok=True)
    destination_descriptor = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
    )
    try:
      while True:
        chunk = os.read(source_descriptor, 1024 * 1024)
        if not chunk:
          break
        os.write(destination_descriptor, chunk)
      os.fsync(destination_descriptor)
    finally:
      os.close(destination_descriptor)
    os.replace(temporary, destination)
  finally:
    os.close(source_descriptor)
    try:
      os.unlink(temporary)
    except FileNotFoundError:
      pass


def publish_staging_tree(
    *,
    publication: PublicationPlan,
    final_log_dir: str | os.PathLike[str],
) -> None:
  """Publish clean logs first and make the result the final atomic commit."""
  final_log_dir = os.path.abspath(os.fspath(final_log_dir))

  result_stat = os.lstat(publication.stage_result_path)
  if not stat.S_ISREG(result_stat.st_mode):
    raise RuntimeError("staged result is not a regular file")

  _publish_staged_logs(publication, final_log_dir)

  os.makedirs(os.path.dirname(publication.final_result_path), exist_ok=True)
  # Same-filesystem hard-link publication is atomic and refuses to overwrite
  # another concurrent run that happened to choose the same timestamped name.
  # Unlink the private name only after the public name exists.
  os.link(
      publication.stage_result_path,
      publication.final_result_path,
      follow_symlinks=False,
  )
  os.unlink(publication.stage_result_path)
  shutil.rmtree(publication.stage_dir, ignore_errors=True)


def _publish_staged_logs(
    publication: PublicationPlan,
    final_log_dir: str | os.PathLike[str],
) -> None:
  """Move diagnostic logs independently from scored-result publication."""
  final_log_dir = os.path.abspath(os.fspath(final_log_dir))
  if os.path.isdir(publication.stage_log_dir):
    for directory, subdirs, files in os.walk(
        publication.stage_log_dir, followlinks=False
    ):
      subdirs.sort()
      files.sort()
      relative_dir = os.path.relpath(directory, publication.stage_log_dir)
      destination_dir = (
          final_log_dir
          if relative_dir == "."
          else os.path.join(final_log_dir, relative_dir)
      )
      os.makedirs(destination_dir, exist_ok=True)
      for filename in files:
        source = os.path.join(directory, filename)
        destination = os.path.join(destination_dir, filename)
        source_stat = os.lstat(source)
        if not stat.S_ISREG(source_stat.st_mode):
          # Never turn a model-controlled symlink or special file into a
          # trusted retained diagnostic. Other regular logs still survive.
          continue
        os.replace(source, destination)


def _admitted_staged_log(
    staged_log: str | None,
    publication: PublicationPlan,
) -> str | None:
  """Admit only this task's regular staged evaluator log."""
  if not staged_log:
    return None
  staged_log = os.path.abspath(staged_log)
  if not _within(publication.stage_log_dir, staged_log):
    return None
  try:
    staged_stat = os.lstat(staged_log)
  except OSError:
    return None
  return staged_log if stat.S_ISREG(staged_stat.st_mode) else None


def _final_log_path(
    staged_log: str | None,
    publication: PublicationPlan,
    final_log_dir: str | os.PathLike[str],
) -> str | None:
  """Map an admitted staged log to its retained final path."""
  if staged_log is None:
    return None
  final_path = os.path.join(
      os.path.abspath(os.fspath(final_log_dir)),
      os.path.relpath(staged_log, publication.stage_log_dir),
  )
  try:
    final_stat = os.lstat(final_path)
  except OSError:
    return None
  return final_path if stat.S_ISREG(final_stat.st_mode) else None


def _bounded_redacted_diagnostic(
    detail: str,
    credential_values: tuple[str, ...],
) -> bytes:
  safe = redact_credential_text(detail, credential_values)
  truncated = safe.encode("utf-8", errors="replace")[:_MAX_DIAGNOSTIC_BYTES]
  # Do not leave a split multi-byte character in a retained UTF-8 text log.
  return truncated.decode("utf-8", errors="ignore").encode("utf-8")


def _write_retained_diagnostic(
    *,
    publication: PublicationPlan,
    final_log_dir: str | os.PathLike[str],
    status: str,
    detail: str,
    credential_values: tuple[str, ...],
) -> str | None:
  """Persist one bounded, redacted failure record outside private staging."""
  final_log_dir = os.path.abspath(os.fspath(final_log_dir))
  os.makedirs(final_log_dir, exist_ok=True)
  stage_name = (
      _DIAGNOSTIC_NAME.sub("-", os.path.basename(publication.stage_dir)).strip(
          "-."
      )
      or "task"
  )
  base = f"{stage_name}__{status}.log"
  destination = os.path.join(final_log_dir, base)
  payload = _bounded_redacted_diagnostic(detail, credential_values)
  try:
    descriptor = os.open(
        destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
    )
  except FileExistsError:
    destination = os.path.join(
        final_log_dir,
        f"{stage_name}__{status}.{uuid.uuid4().hex}.log",
    )
    try:
      descriptor = os.open(
          destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
      )
    except OSError:
      return None
  except OSError:
    return None
  try:
    os.write(descriptor, payload)
    os.fsync(descriptor)
  except OSError:
    try:
      os.unlink(destination)
    except OSError:
      pass
    return None
  finally:
    os.close(descriptor)
  return destination


def _read_staged_result(
    publication: PublicationPlan,
) -> tuple[dict | None, str]:
  """Read one regular, no-follow staged JSON object."""
  flags = os.O_RDONLY
  if hasattr(os, "O_NOFOLLOW"):
    flags |= os.O_NOFOLLOW
  try:
    descriptor = os.open(publication.stage_result_path, flags)
  except OSError:
    return None, "worker did not stage a regular result"
  try:
    result_stat = os.fstat(descriptor)
    if not stat.S_ISREG(result_stat.st_mode):
      return None, "worker staged result is not a regular file"
    with os.fdopen(descriptor, "r", encoding="utf-8") as result_file:
      descriptor = -1
      candidate = json.load(result_file)
  except (OSError, UnicodeDecodeError, json.JSONDecodeError):
    return None, "worker staged result is not valid JSON"
  finally:
    if descriptor >= 0:
      os.close(descriptor)
  if not isinstance(candidate, dict):
    return None, "worker staged result is not a JSON object"
  return candidate, ""


def _stamp_contamination_canary(
    publication: PublicationPlan, task: dict
) -> None:
  """Record the task's canary in the staged result that is about to be public.

  A result holds the trajectory of an attempt at the task, so it carries the
  training-exclusion marker of that task. The marker is added here, after
  inference and scoring of the task have finished, so no model request of the
  run contains it.
  """
  canary = task.get(CONTAMINATION_CANARY_FIELD)
  if not isinstance(canary, str) or not canary:
    return
  candidate, error = _read_staged_result(publication)
  if candidate is None:
    raise RuntimeError(error)
  candidate[CONTAMINATION_CANARY_FIELD] = canary
  atomic_write_json(publication.stage_result_path, candidate)


def _result_identity_matches(candidate: dict, task: dict) -> tuple[bool, str]:
  expected_sample = task.get("sample_id")
  expected_model = task.get("model_dir")
  if not isinstance(expected_sample, str) or not expected_sample:
    return False, "scheduled task has no valid sample identity"
  if not isinstance(expected_model, str) or not expected_model:
    return False, "scheduled task has no valid model identity"
  if (
      not isinstance(candidate.get("sample_id"), str)
      or candidate["sample_id"] != expected_sample
  ):
    return False, "worker staged result has the wrong sample identity"
  if (
      not isinstance(candidate.get("model_name"), str)
      or candidate["model_name"] != expected_model
  ):
    return False, "worker staged result has the wrong model identity"
  expected_inference = task.get("inference_identity")
  if task.get("recheck_assertion") is True:
    # The source result of an assertion recheck may carry no inference
    # identity. When an identity exists, the scheduler carries its exact
    # value rather than comparing it with current task inputs. In either case,
    # require the staged copy to retain precisely what was selected.
    if get_inference_identity(candidate) != expected_inference:
      return (
          False,
          "worker staged result changed the source inference identity",
      )
    return True, ""
  if not isinstance(expected_inference, dict):
    return False, "scheduled task has no host-owned inference identity"
  if get_inference_identity(candidate) != expected_inference:
    return False, "worker staged result has the wrong inference identity"
  return True, ""


def _worker_disposition_marker(value: object) -> EvaluationDisposition | None:
  first_line = next(
      (line for line in str(value or "").splitlines() if line.strip()), ""
  )
  if not first_line.startswith("OUTPUT_DISPOSITION_JSON:"):
    return None
  try:
    candidate = json.loads(first_line.partition(":")[2].strip())
  except (json.JSONDecodeError, TypeError):
    return None
  return EvaluationDisposition.from_mapping(candidate)


def _validated_staged_skip_result(
    publication: PublicationPlan, task: dict
) -> tuple[bool, str]:
  """Admit only a task-bound skip matching the trusted worker marker.

  A worker can fail after writing an inputs-only or otherwise partial JSON
  result. Publishing that file would let a later resume mistake failed
  inference for scoreable work. The worker's non-zero status is authoritative:
  only an explicitly skipped result with a valid disposition may survive it.
  """
  candidate, error = _read_staged_result(publication)
  if candidate is None:
    return False, error
  identity_valid, error = _result_identity_matches(candidate, task)
  if not identity_valid:
    return False, error
  if candidate.get("skipped") is not True:
    return False, "failed worker staged a non-skip partial result"
  disposition = EvaluationDisposition.from_mapping(
      candidate.get("failure_disposition")
  )
  if disposition is None:
    return False, "failed worker staged an invalid skip disposition"
  if candidate.get("skip_kind") != disposition.disposition:
    return False, "failed worker staged a mismatched skip disposition"
  worker_disposition = _worker_disposition_marker(task.get("error_message"))
  if worker_disposition is None:
    return False, "failed worker had no trusted skip disposition marker"
  if worker_disposition.to_record() != disposition.to_record():
    return False, "staged skip contradicts the worker disposition marker"
  return True, ""


def _unresolved_dimension_status_error(status: object) -> str | None:
  """Return why ``status`` is not the plan a failed scoring pass leaves.

  ``mark_unresolved`` writes exactly one entry per scoring dimension, each
  ``error`` (applicable but never resolved) or ``not_applicable``. Anything
  else — a missing or extra dimension, a ``scored`` entry, an unknown state —
  is not the un-scored inference shape and must not be laundered by the
  scoring-failure marker.
  """
  if not isinstance(status, dict):
    return "dimension status is not a mapping"
  if set(status) != set(VERIFIER_DIMS):
    return "dimension status does not cover exactly the scoring dimensions"
  allowed = {DIMENSION_ERROR, DIMENSION_NOT_APPLICABLE}
  for dimension in VERIFIER_DIMS:
    state = status[dimension]
    if state not in allowed:
      return f"dimension {dimension} is {state!r}"
  return None


def _validated_staged_inference_only_result(
    publication: PublicationPlan, task: dict
) -> tuple[bool, str]:
  """Admit a completed, host-attested rollout whose scoring did not conclude.

  The worker's trusted first-line scoring-failure marker is required, and the
  artifact must be exactly the un-scored inference shape: never a skip, never
  carrying verifier verdicts or a scoring identity, and classified
  ``inputs_only`` so a rerun re-scores it without re-rolling. The one
  scoring-owned field a real failure leaves behind is the auditable
  ``verifier_dimension_status`` plan that ``mark_unresolved`` persists; it is
  admitted only when every dimension is ``error`` or ``not_applicable`` (a
  ``scored`` entry means verdicts existed and the artifact is not un-scored). It is published
  as ``published_inference_only`` — it still blocks the aggregate and never
  counts as scored without a valid scoring stamp.
  """
  if task.get("reuse_verifier_votes"):
    # A complete score already exists. Keep it as the source of the next retry.
    return False, "the previous scored result retains its verifier votes"
  if parse_scoring_failure_marker(task.get("error_message")) is None:
    return False, "failed worker had no trusted scoring-failure marker"
  candidate, error = _read_staged_result(publication)
  if candidate is None:
    return False, error
  identity_valid, error = _result_identity_matches(candidate, task)
  if not identity_valid:
    return False, error
  if candidate.get("skipped") is True:
    return False, "scoring-failed worker staged a skip result"
  if SCORING_IDENTITY_FIELD in candidate or VERIFIER_MARKER in candidate:
    return False, "scoring-failed worker staged scoring outputs"
  scoring_keys = sorted(
      str(key) for key in candidate if str(key).startswith("verifier_")
  )
  if scoring_keys and scoring_keys != [VERIFIER_DIMENSION_STATUS]:
    return False, "scoring-failed worker staged scoring outputs"
  if scoring_keys:
    status_error = _unresolved_dimension_status_error(
        candidate[VERIFIER_DIMENSION_STATUS]
    )
    if status_error is not None:
      return (
          False,
          "scoring-failed worker staged a dimension status that is not"
          " unresolved: "
          + status_error,
      )
  inference_identity = get_inference_identity(candidate)
  trace_projection = (
      projection_contract(
          side_effect_digest=side_effect_inventory_digest(FILESYSTEM_PRODUCERS)
      )
      if task.get("do_inference") is True
      and isinstance(inference_identity, dict)
      and inference_identity.get("harness") == "openclaw"
      else None
  )
  if isinstance(trace_projection, dict):
    attestation_valid, attestation_error, attestation = (
        validate_stored_attestation(candidate, trace_projection)
    )
    if not attestation_valid or attestation is None:
      return (
          False,
          "scoring-failed worker staged an invalid projection attestation: "
          + attestation_error,
      )
  if task.get("do_inference") is True:
    if not isinstance(candidate.get("termination_reason"), str):
      return False, "inference-only result has no certified termination reason"
    if not isinstance(candidate.get("final_assertion_verdict"), bool):
      return False, "inference-only result has no completed assertion boundary"
  if classify_result_state(candidate) != "inputs_only":
    return False, "inference-only result is not in the re-scoreable state"
  return True, ""


def _validated_staged_scored_result(
    publication: PublicationPlan, task: dict
) -> tuple[bool, str]:
  """Require a complete, task-bound score before public hard-linking."""
  candidate, error = _read_staged_result(publication)
  if candidate is None:
    return False, error
  identity_valid, error = _result_identity_matches(candidate, task)
  if not identity_valid:
    return False, error
  expected_scoring = task.get("scoring_identity")
  if not isinstance(expected_scoring, dict):
    return False, "scheduled task has no host-owned scoring identity"
  inference_identity = get_inference_identity(candidate)
  trace_projection = (
      projection_contract(
          side_effect_digest=side_effect_inventory_digest(FILESYSTEM_PRODUCERS)
      )
      if task.get("do_inference") is True
      and isinstance(inference_identity, dict)
      and inference_identity.get("harness") == "openclaw"
      else None
  )
  if isinstance(trace_projection, dict):
    attestation_valid, attestation_error, attestation = (
        validate_stored_attestation(candidate, trace_projection)
    )
    if not attestation_valid or attestation is None:
      return (
          False,
          "worker staged an invalid projection attestation: "
          + attestation_error,
      )
  if get_scoring_identity(candidate) != expected_scoring:
    return False, "worker staged result has the wrong scoring identity"
  stamp_valid, stamp_error = validate_scoring_stamp(
      candidate,
      expected_verifier_model=(
          str(expected_scoring["verifier_model"])
          if expected_scoring.get("verifier_model")
          else None
      ),
  )
  if not stamp_valid:
    return False, f"worker staged an invalid scoring stamp: {stamp_error}"
  if task.get("do_inference") is True:
    # ``classify_result_state`` also reads a result without a termination
    # reason, but every freshly inferred staged result must cross both
    # execution boundaries before publication. ``classify_result_state`` below
    # then verifies that the declared reason is in the scoreable set.
    if not isinstance(candidate.get("termination_reason"), str):
      return False, "new inference result has no certified termination reason"
    if not isinstance(candidate.get("final_assertion_verdict"), bool):
      return False, "new inference result has no completed assertion boundary"
  if (
      classify_result_state(
          candidate,
          require_valid_scoring_stamp=True,
      )
      != "scored"
  ):
    return False, "successful worker staged a result that is not fully scored"
  return True, ""


def _marker_detail(marker_path: str, failure_status: str) -> str:
  """Read only the small host-owned teardown marker, without following links."""
  label = failure_status.replace("_", " ")
  flags = os.O_RDONLY
  if hasattr(os, "O_NOFOLLOW"):
    flags |= os.O_NOFOLLOW
  try:
    descriptor = os.open(marker_path, flags)
  except OSError:
    return f"{label}; the detailed marker was unavailable"
  try:
    marker_stat = os.fstat(descriptor)
    if not stat.S_ISREG(marker_stat.st_mode):
      return f"{label}; the detailed marker was not a regular file"
    return os.read(descriptor, _MAX_DIAGNOSTIC_BYTES).decode(
        "utf-8", errors="replace"
    )
  except OSError:
    return f"{label}; the detailed marker could not be read"
  finally:
    os.close(descriptor)


def finalize_staged_tasks(
    scheduled_tasks: list[dict],
    *,
    final_log_dir: str,
    credential_snapshot: CredentialSnapshot | None = None,
) -> dict:
  """Publish completed task output atomically after harness teardown."""
  counts = {"published": 0, "failed": 0}
  credential_values = (
      credential_snapshot.credential_values
      if credential_snapshot is not None
      else ()
  )
  for task in scheduled_tasks:
    publication = task["publication"]
    if not isinstance(publication, PublicationPlan):
      raise TypeError("scheduled task publication must be a PublicationPlan")
    marker_path = os.path.join(publication.stage_dir, _TEARDOWN_FAILURE_MARKER)
    curator_marker_path = os.path.join(
        publication.stage_dir, _CURATOR_FAILURE_MARKER
    )
    with _TEARDOWN_FAILURE_LOCK:
      teardown_detail = _TEARDOWN_FAILURE_DETAILS.pop(
          publication.stage_dir, None
      )
    marker_exists = os.path.lexists(marker_path)
    teardown_failed = teardown_detail is not None or marker_exists
    with _CURATOR_FAILURE_LOCK:
      curator_detail = _CURATOR_FAILURE_DETAILS.pop(publication.stage_dir, None)
    curator_marker_exists = os.path.lexists(curator_marker_path)
    curator_failed = curator_detail is not None or curator_marker_exists
    staged_log = _admitted_staged_log(task.get("log_path"), publication)
    if teardown_failed or curator_failed:
      # A genuine teardown failure takes precedence when both markers exist:
      # the cleanup boundary itself is then untrustworthy.  Otherwise retain
      # the narrower curator_failed status so operators can distinguish an SI
      # consolidation failure from container cleanup trouble.
      failure_status = (
          "teardown_failed" if teardown_failed else "curator_failed"
      )
      failure_detail = teardown_detail if teardown_failed else curator_detail
      failure_marker_path = (
          marker_path if teardown_failed else curator_marker_path
      )
      task["publication_blockers"] = [
          status
          for status, present in (
              ("curator_failed", curator_failed),
              ("teardown_failed", teardown_failed),
          )
          if present
      ]
      if curator_failed:
        task["persistent_pool_state"] = "possibly_modified"
      task["publication_attempted"] = False
      task["publication_status"] = failure_status
      try:
        _publish_staged_logs(publication, final_log_dir)
      except OSError as log_error:
        tqdm.write(
            f"[Sample {task['sample_id']}] Failed to preserve diagnostic"
            f" logs after {failure_status}: {type(log_error).__name__}"
        )
      task["log_path"] = _final_log_path(staged_log, publication, final_log_dir)
      if failure_detail is None:
        failure_detail = _marker_detail(failure_marker_path, failure_status)
      diagnostic = _write_retained_diagnostic(
          publication=publication,
          final_log_dir=final_log_dir,
          status=failure_status,
          detail=failure_detail,
          credential_values=credential_values,
      )
      if diagnostic:
        task["diagnostic_log_path"] = diagnostic
        task[f"{failure_status.removesuffix('_failed')}_error_log"] = diagnostic
      if teardown_failed and curator_failed:
        # Teardown remains the primary status because cleanup integrity is
        # uncertain, but the earlier curator blocker must survive stage
        # deletion as a separate bounded diagnostic.
        if curator_detail is None:
          curator_detail = _marker_detail(curator_marker_path, "curator_failed")
        curator_diagnostic = _write_retained_diagnostic(
            publication=publication,
            final_log_dir=final_log_dir,
            status="curator_failed",
            detail=curator_detail,
            credential_values=credential_values,
        )
        if curator_diagnostic:
          task["curator_error_log"] = curator_diagnostic
      shutil.rmtree(publication.stage_dir, ignore_errors=True)
      counts["failed"] += 1
      continue

    # A failed worker may publish only a canonical typed skip. It can leave an
    # ordinary-looking partial JSON behind before failing; publishing that
    # artifact would let resume/scoring mistake failed inference for a model
    # outcome. A validated skip remains retryable and blocks the aggregate.
    worker_status = task.get("worker_status")
    worker_succeeded = worker_status == "success"
    worker_failed = worker_status == "error"
    staged_skip_valid, staged_skip_error = (
        _validated_staged_skip_result(publication, task)
        if worker_failed
        else (False, "")
    )
    # A completed, host-attested rollout whose scoring did not conclude is the
    # one non-skip failure that may keep its artifact: a rerun then re-scores
    # it instead of paying for (and re-exposing) a whole new rollout.
    staged_inference_only_valid, staged_inference_only_error = (
        _validated_staged_inference_only_result(publication, task)
        if worker_failed and not staged_skip_valid
        else (False, "")
    )
    if (
        not worker_succeeded
        and not staged_skip_valid
        and not staged_inference_only_valid
    ):
      task["publication_attempted"] = False
      task["publication_status"] = "not_attempted"
      try:
        _publish_staged_logs(publication, final_log_dir)
      except OSError as log_error:
        tqdm.write(
            f"[Sample {task['sample_id']}] Failed to preserve diagnostic"
            f" logs after worker failure: {type(log_error).__name__}"
        )
      task["log_path"] = _final_log_path(staged_log, publication, final_log_dir)
      diagnostic = _write_retained_diagnostic(
          publication=publication,
          final_log_dir=final_log_dir,
          status="worker_failed",
          detail="\n".join(
              part
              for part in (
                  staged_skip_error,
                  staged_inference_only_error,
                  str(task.get("error_message") or ""),
              )
              if part
          ),
          credential_values=credential_values,
      )
      if diagnostic:
        task["diagnostic_log_path"] = diagnostic
        task["worker_error_log"] = diagnostic
      shutil.rmtree(publication.stage_dir, ignore_errors=True)
      counts["failed"] += 1
      continue

    if worker_succeeded:
      staged_score_valid, staged_score_error = _validated_staged_scored_result(
          publication, task
      )
      if not staged_score_valid:
        task["publication_attempted"] = False
        task["publication_status"] = "validation_failed"
        try:
          _publish_staged_logs(publication, final_log_dir)
        except OSError as log_error:
          tqdm.write(
              f"[Sample {task['sample_id']}] Failed to preserve diagnostic"
              " logs after result validation failure:"
              f" {type(log_error).__name__}"
          )
        task["log_path"] = _final_log_path(
            staged_log, publication, final_log_dir
        )
        diagnostic = _write_retained_diagnostic(
            publication=publication,
            final_log_dir=final_log_dir,
            status="validation_failed",
            detail=staged_score_error,
            credential_values=credential_values,
        )
        if diagnostic:
          task["diagnostic_log_path"] = diagnostic
          task["validation_error_log"] = diagnostic
        shutil.rmtree(publication.stage_dir, ignore_errors=True)
        counts["failed"] += 1
        continue

    task["publication_attempted"] = True
    try:
      _stamp_contamination_canary(publication, task)
      publish_staging_tree(
          publication=publication,
          final_log_dir=final_log_dir,
      )
    except Exception as error:  # noqa: BLE001
      task["publication_status"] = "publication_failed"
      try:
        _publish_staged_logs(publication, final_log_dir)
      except OSError as log_error:
        tqdm.write(
            f"[Sample {task['sample_id']}] Failed to preserve diagnostic"
            f" logs after publication failure: {type(log_error).__name__}"
        )
      task["log_path"] = _final_log_path(staged_log, publication, final_log_dir)
      diagnostic = _write_retained_diagnostic(
          publication=publication,
          final_log_dir=final_log_dir,
          status="publication_failed",
          detail=f"{type(error).__name__}: {error}",
          credential_values=credential_values,
      )
      if diagnostic:
        task["diagnostic_log_path"] = diagnostic
        task["publication_error_log"] = diagnostic
      shutil.rmtree(publication.stage_dir, ignore_errors=True)
      counts["failed"] += 1
      tqdm.write(
          f"[Sample {task['sample_id']}] Staged output could not be published:"
          f" {type(error).__name__}; aggregate publication will be blocked"
      )
      continue
    if staged_log:
      task["log_path"] = _final_log_path(staged_log, publication, final_log_dir)
    task["publication_status"] = (
        PUBLISHED_INFERENCE_ONLY_STATUS
        if staged_inference_only_valid
        else "published"
    )
    counts["published"] += 1
  return counts


def record_teardown_failure(
    stage_dir: str,
    error: BaseException,
    credential_snapshot: CredentialSnapshot | None,
) -> None:
  """Record a host-side teardown failure so publication cannot proceed."""
  absolute_stage_dir = os.path.abspath(stage_dir)
  credential_values = (
      credential_snapshot.credential_values
      if credential_snapshot is not None
      else ()
  )
  detail = _bounded_redacted_diagnostic(
      f"{type(error).__name__}: {error}", credential_values
  ).decode("utf-8", errors="replace")
  with _TEARDOWN_FAILURE_LOCK:
    _TEARDOWN_FAILURE_DETAILS[absolute_stage_dir] = detail
  marker_path = os.path.join(stage_dir, _TEARDOWN_FAILURE_MARKER)
  try:
    descriptor = os.open(
        marker_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
    )
    try:
      os.write(descriptor, detail.encode("utf-8", errors="replace"))
      os.fsync(descriptor)
    finally:
      os.close(descriptor)
  except OSError:
    # The in-memory record above remains authoritative for this process.
    pass


def record_curator_failure(
    stage_dir: str,
    error: BaseException,
    credential_snapshot: CredentialSnapshot | None,
) -> None:
  """Record a trusted curator failure without pretending cleanup failed.

  The marker is host-owned and written only after the runner's structured
  curator endpoint reports failure.  Finalization retains diagnostics but
  refuses to publish the staged score, leaving the sample unresolved.
  """
  absolute_stage_dir = os.path.abspath(stage_dir)
  credential_values = (
      credential_snapshot.credential_values
      if credential_snapshot is not None
      else ()
  )
  detail = _bounded_redacted_diagnostic(
      f"{type(error).__name__}: {error}", credential_values
  ).decode("utf-8", errors="replace")
  with _CURATOR_FAILURE_LOCK:
    _CURATOR_FAILURE_DETAILS[absolute_stage_dir] = detail
  marker_path = os.path.join(stage_dir, _CURATOR_FAILURE_MARKER)
  try:
    descriptor = os.open(
        marker_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
    )
    try:
      os.write(descriptor, detail.encode("utf-8", errors="replace"))
      os.fsync(descriptor)
    finally:
      os.close(descriptor)
  except OSError:
    # The in-memory record above remains authoritative for this process.
    pass
