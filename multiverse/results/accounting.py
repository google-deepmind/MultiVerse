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

"""Exact scheduled-cell outcome accounting and aggregate publication gate."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
from typing import Any

from multiverse.exceptions import EvaluationDisposition
from multiverse.exceptions import UnresolvedFailure
from multiverse.exceptions import validate_security_diagnostic_record
from multiverse.harnesses.openclaw.projection import canonical_json_digest
from multiverse.results.inference_identity import get_inference_identity
from multiverse.results.inference_identity import get_scoring_identity
from multiverse.results.inference_identity import INFERENCE_IDENTITY_SCHEMA_VERSION
from multiverse.results.inference_identity import SCORING_IDENTITY_SCHEMA_VERSION
from multiverse.results.paths import run_timestamp_sort_key
from multiverse.results.persistence import atomic_write_json
from multiverse.results.publication import PublicationPlan
from multiverse.results.scoring_failure import parse_scoring_failure_marker
from multiverse.results.scoring_failure import PUBLISHED_INFERENCE_ONLY_STATUS
from multiverse.results.scoring_failure import SCORING_FAILED_REASON
from multiverse.results.state import classify_result_state
from multiverse.verification.score_outputs import has_autorater_outputs
from multiverse.verification.scoring import validate_scoring_stamp

_TERMINAL_OUTCOME_CATEGORIES = (
    "ordinary_model_outcome",
    "security_invalid",
    "setup_infra",
    "transient_infra",
)

_FINAL_GATE_STATES = ("final", "summary_pending")
OUTCOME_SCHEMA_VERSION = 3
_CASE_BINDING_SCHEMA_VERSION = 1
_AGGREGATE_BINDING_SCHEMA_VERSION = 1
_HISTORICAL_ASSERTION_RECHECK_MODE = "historical_assertion_recheck"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_AGGREGATE_ARTIFACT_NAMES = (
    "result_summary.csv",
    "scoring_disagreements.json",
)


def _read_regular_artifact(path: str) -> tuple[bytes, dict[str, Any]]:
  """Read one exact regular JSON artifact without following a symlink."""
  flags = os.O_RDONLY
  if hasattr(os, "O_NOFOLLOW"):
    flags |= os.O_NOFOLLOW
  descriptor = os.open(path, flags)
  try:
    metadata = os.fstat(descriptor)
    if not stat.S_ISREG(metadata.st_mode):
      raise RuntimeError("bound result artifact is not a regular file")
    chunks = []
    while True:
      chunk = os.read(descriptor, 1024 * 1024)
      if not chunk:
        break
      chunks.append(chunk)
  finally:
    os.close(descriptor)
  raw = b"".join(chunks)
  try:
    payload = json.loads(raw.decode("utf-8"))
  except (UnicodeDecodeError, json.JSONDecodeError) as error:
    raise RuntimeError("bound result artifact is not valid JSON") from error
  if not isinstance(payload, dict):
    raise RuntimeError("bound result artifact is not a JSON object")
  return raw, payload


def _artifact_identifier(eval_dir: str, result_path: str) -> str:
  eval_dir = os.path.abspath(eval_dir)
  result_path = os.path.abspath(result_path)
  try:
    inside = os.path.commonpath((eval_dir, result_path)) == eval_dir
  except ValueError:
    inside = False
  if not inside:
    raise RuntimeError("declared result artifact escaped the evaluation")
  identifier = os.path.relpath(result_path, eval_dir)
  if identifier == "." or identifier.startswith(".." + os.sep):
    raise RuntimeError("declared result artifact identifier is invalid")
  return Path(identifier).as_posix()


def _non_openclaw_projection_binding(
    scoring_identity: dict[str, Any],
) -> dict[str, Any]:
  """Preserve the existing accounting shape for other harnesses."""
  return {
      "projection_attestation_sha256": None,
      "evidence_certificate": {
          "disposition": "not_required",
          "sha256": None,
      },
      "trace_projection": {
          "projection_protocol": "not_applicable",
          "policy": "not_applicable",
          "scored_view": "not_applicable",
          "trace_format": "not_applicable",
          "side_effect_policy_digest": None,
          "route_side_effect_policy_digest": None,
          "verifier_semantics": scoring_identity.get("scoring_semantics"),
          "evidence_status": "not_required",
      },
  }


def _case_execution_mode(case: dict) -> str:
  if case.get("recheck_assertion") is True or (
      case.get("execution_mode") == _HISTORICAL_ASSERTION_RECHECK_MODE
  ):
    return _HISTORICAL_ASSERTION_RECHECK_MODE
  if not bool(case.get("scheduled")):
    return "fully_resumed"
  if bool(case.get("do_inference")):
    return "fresh_inference"
  return "score_only_reused"


def _build_case_binding(
    case: dict,
    *,
    result_path: str,
    eval_dir: str,
) -> dict[str, Any]:
  raw, payload = _read_regular_artifact(result_path)
  sample_id = str(case.get("sample_id") or "")
  model_dir = str(case.get("model_dir") or "")
  if (
      str(payload.get("sample_id") or "") != sample_id
      or str(payload.get("model_name") or "") != model_dir
  ):
    raise RuntimeError("declared result artifact identity does not match")
  if (
      classify_result_state(
          payload,
          retry_budgeted=False,
          require_valid_scoring_stamp=True,
      )
      != "scored"
  ):
    raise RuntimeError("declared result artifact is not fully scored")
  inference_identity = get_inference_identity(payload)
  scoring_identity = get_scoring_identity(payload)
  execution_mode = _case_execution_mode(case)
  historical_recheck = execution_mode == _HISTORICAL_ASSERTION_RECHECK_MODE
  if not isinstance(scoring_identity, dict):
    raise RuntimeError("declared result artifact scoring identity is missing")
  if scoring_identity.get("schema_version") != SCORING_IDENTITY_SCHEMA_VERSION:
    raise RuntimeError("declared result artifact identity schema is stale")
  historical_identity_status = None
  if historical_recheck:
    if inference_identity is None:
      inference_identity_sha256 = None
      historical_identity_status = "missing"
    elif isinstance(inference_identity, dict):
      inference_identity_sha256 = canonical_json_digest(inference_identity)
      historical_identity_status = (
          "current_schema"
          if inference_identity.get("schema_version")
          == INFERENCE_IDENTITY_SCHEMA_VERSION
          else "stale_schema"
      )
    else:
      raise RuntimeError(
          "assertion recheck source has an invalid inference identity"
      )
  else:
    if not isinstance(inference_identity, dict):
      raise RuntimeError("declared result artifact identities are missing")
    if (
        inference_identity.get("schema_version")
        != INFERENCE_IDENTITY_SCHEMA_VERSION
    ):
      raise RuntimeError("declared result artifact identity schema is stale")
    inference_identity_sha256 = canonical_json_digest(inference_identity)
  source_harness = (
      inference_identity.get("harness")
      if isinstance(inference_identity, dict)
      else scoring_identity.get("harness")
  )
  projection = (
      {}
      if historical_recheck or source_harness == "openclaw"
      else _non_openclaw_projection_binding(scoring_identity)
  )
  binding = {
      "schema_version": _CASE_BINDING_SCHEMA_VERSION,
      "sample_id": sample_id,
      "action_model": str(case.get("action_model") or ""),
      "model_dir": model_dir,
      "result_artifact": {
          "identifier": _artifact_identifier(eval_dir, result_path),
          "sha256": hashlib.sha256(raw).hexdigest(),
      },
      "inference_identity_sha256": inference_identity_sha256,
      "scoring_identity_sha256": canonical_json_digest(scoring_identity),
      **projection,
      "execution_mode": execution_mode,
  }
  if historical_recheck:
    binding["historical_inference_identity_status"] = historical_identity_status
  return binding


def _projection_compatibility(bindings: list[dict[str, Any]]) -> dict | None:
  """Preserve projection accounting only for unaffected harnesses."""
  projected = [binding for binding in bindings if "trace_projection" in binding]
  if not projected:
    return None
  if len(projected) != len(bindings):
    raise RuntimeError("declared accounting shapes are incompatible")
  signatures = set()
  for binding in projected:
    projection = binding["trace_projection"]
    if projection["policy"] != "not_applicable":
      raise RuntimeError("declared projection policy is unsupported")
    signatures.add(
        canonical_json_digest({
            "compatibility_class": "non_openclaw",
            "projection_protocol": projection["projection_protocol"],
            "scored_view": projection["scored_view"],
            "trace_format": projection["trace_format"],
            "side_effect_policy_digest": projection[
                "side_effect_policy_digest"
            ],
            "verifier_semantics": projection["verifier_semantics"],
        })
    )
  if len(signatures) != 1:
    raise RuntimeError(
        "declared projection views are not publication compatible"
    )
  return {
      "schema_version": 1,
      "compatibility_class": "non_openclaw",
      "signature_sha256": next(iter(signatures)),
      "case_count": len(bindings),
  }


def _validate_case_binding(eval_dir: str, binding: object) -> dict:
  if not isinstance(binding, dict):
    raise RuntimeError("outcome report has an invalid case binding")
  artifact = binding.get("result_artifact")
  if (
      binding.get("schema_version") != _CASE_BINDING_SCHEMA_VERSION
      or not isinstance(artifact, dict)
      or set(artifact) != {"identifier", "sha256"}
      or not isinstance(artifact.get("identifier"), str)
      or not artifact["identifier"]
      or not isinstance(artifact.get("sha256"), str)
      or _SHA256_RE.fullmatch(artifact["sha256"]) is None
      or binding.get("execution_mode")
      not in {
          "fresh_inference",
          "score_only_reused",
          "fully_resumed",
          _HISTORICAL_ASSERTION_RECHECK_MODE,
      }
  ):
    raise RuntimeError("outcome report has an invalid case binding")
  identifier = artifact["identifier"]
  candidate = os.path.abspath(os.path.join(eval_dir, identifier))
  if _artifact_identifier(eval_dir, candidate) != Path(identifier).as_posix():
    raise RuntimeError("outcome case artifact identifier is not canonical")
  rebuilt = _build_case_binding(
      binding,
      result_path=candidate,
      eval_dir=eval_dir,
  )
  # The stored execution mode is host scheduling evidence and is not derived
  # from the result bytes. Preserve it while recomputing every other field.
  rebuilt["execution_mode"] = binding["execution_mode"]
  if rebuilt != binding:
    raise RuntimeError("outcome case binding does not match its result")
  return rebuilt


def _aggregate_artifact_bindings(eval_dir: str) -> list[dict[str, str]]:
  records = []
  for name in _AGGREGATE_ARTIFACT_NAMES:
    path = os.path.join(eval_dir, name)
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
      flags |= os.O_NOFOLLOW
    descriptor = os.open(path, flags)
    digest = hashlib.sha256()
    try:
      metadata = os.fstat(descriptor)
      if not stat.S_ISREG(metadata.st_mode):
        raise RuntimeError("aggregate artifact is not a regular file")
      while True:
        chunk = os.read(descriptor, 1024 * 1024)
        if not chunk:
          break
        digest.update(chunk)
    finally:
      os.close(descriptor)
    records.append({"identifier": name, "sha256": digest.hexdigest()})
  return records


def validate_outcome_bindings(
    eval_dir: str, report: dict, *, require_aggregate_artifacts: bool
) -> list[str]:
  """Reopen every declared case and aggregate artifact by exact identity."""
  declared_cases = report.get("declared_cases")
  if not isinstance(declared_cases, list) or not declared_cases:
    raise RuntimeError("outcome report has no declared case bindings")
  validated = [
      _validate_case_binding(eval_dir, binding) for binding in declared_cases
  ]
  if report.get("projection_compatibility") != _projection_compatibility(
      validated
  ):
    raise RuntimeError("outcome projection compatibility binding changed")
  aggregate = report.get("aggregate_artifacts")
  if require_aggregate_artifacts:
    if report.get(
        "aggregate_binding_schema_version"
    ) != _AGGREGATE_BINDING_SCHEMA_VERSION or aggregate != _aggregate_artifact_bindings(
        eval_dir
    ):
      raise RuntimeError("outcome aggregate artifact binding changed")
  elif aggregate not in (None, []):
    raise RuntimeError("summary-pending outcome has premature artifacts")
  return [
      os.path.join(eval_dir, case["result_artifact"]["identifier"])
      for case in validated
  ]


def _durable_atomic_write_json(path: str, payload: dict) -> None:
  """Atomically replace one gate report and sync it before returning."""
  atomic_write_json(path, payload, indent=2)
  descriptor = os.open(path, os.O_RDONLY)
  try:
    os.fsync(descriptor)
  finally:
    os.close(descriptor)
  directory_descriptor = os.open(
      os.path.dirname(path) or ".",
      os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
  )
  try:
    os.fsync(directory_descriptor)
  finally:
    os.close(directory_descriptor)


def _unresolved_failure_from_error(value: object) -> dict | None:
  """Extract only the worker-owned bounded unresolved marker."""
  first_line = next(
      (line for line in str(value or "").splitlines() if line.strip()), ""
  )
  if not first_line.startswith("OUTPUT_UNRESOLVED_JSON:"):
    return None
  try:
    candidate = json.loads(first_line.partition(":")[2].strip())
  except (json.JSONDecodeError, TypeError):
    return None
  failure = UnresolvedFailure.from_mapping(candidate)
  return failure.to_record() if failure is not None else None


def scheduled_case_outcome(task: dict) -> dict:
  """Classify one exact scheduled result without scanning sibling files."""
  publication = task.get("publication")
  result_path = (
      publication.final_result_path
      if isinstance(publication, PublicationPlan)
      else str(task.get("expected_result_path") or "")
  )
  case = {
      "sample_id": str(task.get("sample_id") or ""),
      "selection_ordinal": int(task.get("selection_ordinal") or 0),
      "action_model": str(task.get("action_model") or ""),
      "model_dir": str(task.get("model_dir") or ""),
      "verifier_model": str(task.get("verifier_model") or ""),
      "harness": task.get("harness"),
      "agent": task.get("agent"),
      "result_path": result_path,
      "category": "unresolved",
      "reason": "missing_expected_result_path",
  }
  diagnostic_log_path = task.get("diagnostic_log_path")
  if diagnostic_log_path:
    case["diagnostic_log_path"] = str(diagnostic_log_path)
  publication_blockers = task.get("publication_blockers")
  if isinstance(publication_blockers, list):
    case["publication_blockers"] = [
        str(blocker) for blocker in publication_blockers
    ]
  for field in ("curator_error_log", "teardown_error_log"):
    if task.get(field):
      case[field] = str(task[field])
  if task.get("persistent_pool_state"):
    case["persistent_pool_state"] = str(task["persistent_pool_state"])
  publication_status = task.get("publication_status")
  if publication_status == PUBLISHED_INFERENCE_ONLY_STATUS:
    # Inference artifact retained, scoring pending: still unresolved (blocks
    # the aggregate, never counted as scored) but distinguishable from
    # worker_failed, and the rerun re-scores it without re-rolling.
    scoring_failure = parse_scoring_failure_marker(task.get("error_message"))
    case["reason"] = SCORING_FAILED_REASON
    case["worker_status"] = str(task.get("worker_status") or "missing")
    if scoring_failure is not None:
      case["scoring_failure"] = scoring_failure.to_record()
    return case
  if (
      publication_status == "not_attempted"
      and task.get("worker_status") != "success"
  ):
    unresolved_failure = _unresolved_failure_from_error(
        task.get("error_message")
    )
    case["reason"] = (
        unresolved_failure["error_kind"]
        if unresolved_failure is not None
        else "worker_failed"
    )
    case["worker_status"] = str(task.get("worker_status") or "missing")
    if unresolved_failure is not None:
      case["unresolved_failure"] = unresolved_failure
    return case
  if publication_status in {
      "curator_failed",
      "teardown_failed",
      "publication_failed",
      "validation_failed",
  }:
    case["reason"] = publication_status
    return case
  if not result_path:
    return case
  try:
    with open(result_path, encoding="utf-8") as file:
      result = json.load(file)
  except FileNotFoundError:
    case["reason"] = "result_missing"
    return case
  except (OSError, json.JSONDecodeError):
    case["reason"] = "result_unreadable"
    return case
  if not isinstance(result, dict):
    case["reason"] = "result_shape_invalid"
    return case

  result_sample_id = str(result.get("sample_id") or "")
  if not result_sample_id:
    case["reason"] = "result_sample_id_missing"
    return case
  if result_sample_id != case["sample_id"]:
    case["reason"] = "result_sample_id_mismatch"
    return case
  result_model = str(result.get("model_name") or "")
  if not result_model:
    case["reason"] = "result_model_missing"
    return case
  if result_model != case["model_dir"]:
    case["reason"] = "result_model_mismatch"
    return case

  if result.get("skipped") is True:
    typed = EvaluationDisposition.from_mapping(
        result.get("failure_disposition")
    )
    if typed is None:
      case["reason"] = "failure_disposition_invalid"
      return case
    disposition = typed.to_record()
    if result.get("skip_kind") != disposition["disposition"]:
      case["reason"] = "failure_disposition_mismatch"
      return case
    category = {
        "security_failure": "security_invalid",
        "setup_infra": "setup_infra",
        "transient_infra": "transient_infra",
    }[disposition["disposition"]]
    case.update({
        "category": category,
        "reason": disposition["error_kind"],
        "failure_disposition": disposition,
    })
    if category == "security_invalid" and "security_diagnostic" in result:
      security_diagnostic = validate_security_diagnostic_record(
          result.get("security_diagnostic"),
          error_kind=disposition["error_kind"],
      )
      if security_diagnostic is None:
        case.update({
            "category": "unresolved",
            "reason": "security_diagnostic_invalid",
        })
        case.pop("failure_disposition", None)
        return case
      case["security_diagnostic"] = security_diagnostic
    return case

  if (
      classify_result_state(
          result,
          retry_budgeted=False,
          require_valid_scoring_stamp=True,
      )
      == "scored"
  ):
    case.update({
        "category": "ordinary_model_outcome",
        "reason": str(result.get("termination_reason") or "completed"),
    })
    return case

  if has_autorater_outputs(result):
    stamp_valid, stamp_error = validate_scoring_stamp(
        result,
        expected_verifier_model=(case["verifier_model"] or None),
    )
    if not stamp_valid:
      case["reason"] = "result_scoring_stamp_invalid"
      case["scoring_stamp_error"] = stamp_error
      return case

  scorer_failure = task.get("scorer_failure")
  if isinstance(scorer_failure, dict):
    case["reason"] = "scorer_failure"
    case["scorer_failure"] = {
        "eval_name": str(task.get("eval_name") or ""),
        "sample_id": case["sample_id"],
        "action_model": case["action_model"],
        "verifier_model": case["verifier_model"],
        **scorer_failure,
    }
  else:
    case["reason"] = "result_not_fully_scored"
  return case


def _counts(items: list[dict]) -> dict:
  counts = {category: 0 for category in _TERMINAL_OUTCOME_CATEGORIES}
  counts["unresolved"] = 0
  counts["worker_failed"] = 0
  for item in items:
    counts[item["category"]] += 1
    if item["category"] == "unresolved" and item["reason"] == "worker_failed":
      counts["worker_failed"] += 1
  attempted = len(items)
  terminal = sum(counts[key] for key in _TERMINAL_OUTCOME_CATEGORIES)
  return {
      "attempted": attempted,
      "scored": counts["ordinary_model_outcome"],
      **counts,
      "terminal_total": terminal,
      "reconciled": terminal == attempted and counts["unresolved"] == 0,
  }


def _declared_case_records(selected_cases: list[dict]) -> list[dict]:
  """Return the stable identities used before artifact certification."""
  return [
      {
          "sample_id": str(case.get("sample_id") or ""),
          "action_model": str(case.get("action_model") or ""),
          "model_dir": str(case.get("model_dir") or ""),
      }
      for case in selected_cases
  ]


def _declared_case_bindings(
    selected_cases: list[dict], report: dict, *, eval_dir: str
) -> list[dict]:
  scheduled_paths = {
      (
          str(case.get("sample_id") or ""),
          str(case.get("action_model") or ""),
      ): str(case.get("result_path") or "")
      for case in report.get("cases") or []
      if isinstance(case, dict)
  }
  bindings = []
  for case in selected_cases:
    identity = (
        str(case.get("sample_id") or ""),
        str(case.get("action_model") or ""),
    )
    result_path = (
        scheduled_paths.get(identity, "")
        if bool(case.get("scheduled"))
        else str(case.get("result_path_at_start") or "")
    )
    if not result_path:
      # Tests and callers that already know a final path may supply it
      # directly; real schedules use the two authoritative branches above.
      result_path = str(case.get("expected_result_path") or "")
    if not result_path:
      raise RuntimeError("declared case has no exact result artifact")
    bindings.append(
        _build_case_binding(case, result_path=result_path, eval_dir=eval_dir)
    )
  return bindings


def write_pending_outcome_accounting(
    results_dir: str,
    eval_name: str,
    run_ts: str,
    selected_cases: list[dict],
) -> dict:
  """Close the aggregate gate before any scheduled worker can publish.

  The same timestamped file is replaced by exact observed accounting after
  workers finish. If the runner dies between per-case publication and that
  final pass, this durable pending record prevents CSV/viewer code from
  mistaking the partial run for a result tree with no gate.
  """
  pending_cases = [
      {
          "sample_id": str(case.get("sample_id") or ""),
          "selection_ordinal": int(case.get("selection_ordinal") or 0),
          "action_model": str(case.get("action_model") or ""),
          "model_dir": str(case.get("model_dir") or ""),
          "harness": case.get("harness"),
          "agent": case.get("agent"),
          "category": "unresolved",
          "reason": "evaluation_in_progress",
      }
      for case in selected_cases
      if bool(case.get("scheduled"))
  ]
  cells = []
  for action_model in dict.fromkeys(
      case["action_model"] for case in pending_cases
  ):
    members = [
        case for case in pending_cases if case["action_model"] == action_model
    ]
    cells.append({"action_model": action_model, **_counts(members)})
  declared_cases = _declared_case_records(selected_cases)
  report = {
      "schema_version": OUTCOME_SCHEMA_VERSION,
      "eval_name": eval_name,
      "run_ts": run_ts,
      **_counts(pending_cases),
      "cells": cells,
      "cases": pending_cases,
      "aggregate_complete": False,
      "scheduled_publication_gate_passed": False,
      "declared_case_count": len(declared_cases),
      "declared_cases": declared_cases,
      "declared_matrix_fully_scored": False,
      "publication_gate_passed": False,
      "publication_gate_state": "pending",
  }
  path = os.path.join(results_dir, eval_name, f"outcome_report.{run_ts}.json")
  os.makedirs(os.path.dirname(path), exist_ok=True)
  _durable_atomic_write_json(path, report)
  report["path"] = path
  return report


def write_interrupted_outcome_accounting(
    report: dict, *, cleanup_failure_reason: str | None = None
) -> dict:
  """Replace one live pending gate with explicit interrupted evidence.

  An operator interrupt is not a scored or infrastructure outcome. Keep any
  observed checkpoints, leave unfinished cases unresolved, and keep the
  aggregate gate closed.
  The distinct state prevents a runner that has already exited cleanly from
  leaving behind the factually stale ``evaluation_in_progress`` marker.
  """
  path = str(report.get("path") or "")
  if not path:
    raise RuntimeError("interrupted outcome report has no exact path")
  try:
    with open(path, encoding="utf-8") as report_file:
      current = json.load(report_file)
  except (OSError, json.JSONDecodeError) as error:
    raise RuntimeError("current outcome gate could not be read") from error
  if (
      not isinstance(current, dict)
      or current.get("schema_version") != OUTCOME_SCHEMA_VERSION
  ):
    raise RuntimeError("current outcome gate has an invalid schema")
  if current.get("eval_name") != report.get("eval_name") or current.get(
      "run_ts"
  ) != report.get("run_ts"):
    raise RuntimeError("current outcome gate identity changed")

  state = current.get("publication_gate_state")
  gate_passed = current.get("publication_gate_passed")
  if state == "final":
    # A signal delivered after final certification must not roll that durable
    # fact back to a stale in-memory pending snapshot.
    report.clear()
    report.update(current)
    report["path"] = path
    return report
  if state in {"provisional", "summary_pending"}:
    if gate_passed is not False:
      raise RuntimeError("non-final interrupted gate must already be closed")
    # Preserve the authoritative accounting fields and gate state. Interruption
    # metadata is additive evidence only; it cannot roll exact counts back to
    # the stale in-memory pending snapshot.
    persisted = dict(current)
    persisted["interruption"] = {
        "reason": "operator_interrupt",
        "cleanup_status": "failed" if cleanup_failure_reason else "complete",
        **(
            {
                "cleanup_failure_reason": str(cleanup_failure_reason),
            }
            if cleanup_failure_reason
            else {}
        ),
    }
    _durable_atomic_write_json(path, persisted)
    report.clear()
    report.update(persisted)
    report["path"] = path
    return report
  if state not in {"pending", "interrupted", "interrupted_cleanup_failed"}:
    raise RuntimeError("outcome gate is not interruptible")
  if gate_passed is not False:
    raise RuntimeError("interrupted outcome gate must remain closed")

  persisted = dict(current)
  cases = persisted.get("cases")
  if not isinstance(cases, list):
    raise RuntimeError("pending outcome report has invalid cases")
  interrupted_cases = []
  for case in cases:
    if not isinstance(case, dict):
      raise RuntimeError("pending outcome report has an invalid case")
    interrupted_case = dict(case)
    if (
        interrupted_case.get("category") == "unresolved"
        and interrupted_case.get("reason") == "evaluation_in_progress"
    ):
      interrupted_case["reason"] = (
          "evaluation_interrupted_cleanup_failed"
          if cleanup_failure_reason
          else "evaluation_interrupted"
      )
    interrupted_cases.append(interrupted_case)
  persisted["cases"] = interrupted_cases
  persisted["publication_gate_state"] = (
      "interrupted_cleanup_failed" if cleanup_failure_reason else "interrupted"
  )
  persisted["publication_gate_passed"] = False
  persisted["aggregate_complete"] = False
  persisted["reconciled"] = False
  persisted["interruption"] = {
      "reason": "operator_interrupt",
      "cleanup_status": "failed" if cleanup_failure_reason else "complete",
      **(
          {"cleanup_failure_reason": str(cleanup_failure_reason)}
          if cleanup_failure_reason
          else {}
      ),
  }

  _durable_atomic_write_json(path, persisted)
  try:
    with open(path, encoding="utf-8") as report_file:
      readback = json.load(report_file)
  except (OSError, json.JSONDecodeError) as error:
    raise RuntimeError(
        "interrupted outcome report could not be read back"
    ) from error
  if readback != persisted:
    raise RuntimeError("interrupted outcome report readback did not match")
  report.clear()
  report.update(persisted)
  report["path"] = path
  return report


def write_outcome_accounting(
    results_dir: str,
    eval_name: str,
    run_ts: str,
    scheduled_tasks: list[dict],
    *,
    curator_finalization: dict | None = None,
    declared_cases: list[dict] | None = None,
) -> dict:
  """Persist exact scored/attempted accounting and publication gate state."""
  cases = []
  seen = set()
  for task in scheduled_tasks:
    case = scheduled_case_outcome(task)
    identity = (case["sample_id"], case["action_model"])
    if identity in seen:
      case["category"] = "unresolved"
      case["reason"] = "duplicate_scheduled_identity"
    seen.add(identity)
    cases.append(case)

  cells = []
  for action_model in dict.fromkeys(case["action_model"] for case in cases):
    members = [case for case in cases if case["action_model"] == action_model]
    cells.append({"action_model": action_model, **_counts(members)})

  report = {
      "schema_version": OUTCOME_SCHEMA_VERSION,
      "eval_name": eval_name,
      "run_ts": run_ts,
      **_counts(cases),
      "cells": cells,
      "cases": cases,
  }
  if declared_cases is not None:
    # Interrupted resume still has the original selection, not just the
    # subset scheduled this time. Retain that denominator without certifying
    # the unfinished matrix or binding missing result artifacts.
    report["declared_cases"] = _declared_case_records(declared_cases)
    report["declared_case_count"] = len(declared_cases)
    report["declared_matrix_fully_scored"] = False
  if curator_finalization is not None:
    # This record is already bounded/redacted by the runner. Include it in
    # the first atomic write: certification persistence can fail (or the
    # process can stop) before the later declared-matrix finalization pass.
    report["curator_finalization"] = dict(curator_finalization)
  # A terminal skip is a real, publishable per-case outcome, but it is not a
  # score.  Reconciliation alone therefore cannot authorize the ordinary
  # aggregate, because omitting skipped cases would shrink its denominator.
  # Preserve every exact result and this report, while requiring complete
  # ordinary scoring before result_summary.csv is generated.
  # An invocation that scheduled nothing (a mop-up rerun whose cells were all
  # resumed) has no unscored scheduled case, so it must not mark an already
  # complete aggregate incomplete. The empty-matrix guard lives in
  # finalize_outcome_accounting, which requires declared_attempted > 0.
  report["aggregate_complete"] = (
      report["reconciled"]
      and report["scored"] == report["attempted"]
      and all(
          cell["reconciled"]
          and cell["attempted"] > 0
          and cell["scored"] == cell["attempted"]
          for cell in cells
      )
  )
  # This is only the scheduled subset. Keep the externally-consumed gate
  # closed until the runner has durably bound and verified the full declared
  # selection (including resumed cells) and exact run-input evidence.
  report["scheduled_publication_gate_passed"] = report["aggregate_complete"]
  report["publication_gate_passed"] = False
  report["publication_gate_state"] = "provisional"
  path = os.path.join(results_dir, eval_name, f"outcome_report.{run_ts}.json")
  os.makedirs(os.path.dirname(path), exist_ok=True)
  _durable_atomic_write_json(path, report)
  report["path"] = path

  print("\n" + "=" * 80)
  print("CURRENT-RUN OUTCOME ACCOUNTING")
  print("=" * 80)
  if not cells:
    print("No task/model cases were scheduled by this invocation.")
  for cell in cells:
    print(
        f"{cell['action_model']}: scored/attempted"
        f" {cell['scored']}/{cell['attempted']}"
        f"; security={cell['security_invalid']}"
        f", setup_infra={cell['setup_infra']}"
        f", transient_infra={cell['transient_infra']}"
        f", worker_failed={cell['worker_failed']}"
        f", unresolved={cell['unresolved']}"
    )
  gate = "PASSED" if report["scheduled_publication_gate_passed"] else "BLOCKED"
  print(f"Scheduled-outcome accounting gate: {gate}")
  print("Final declared-matrix publication gate: PENDING")
  print(f"Detailed accounting: {path}")
  print("=" * 80 + "\n")
  return report


def finalize_outcome_accounting(
    report: dict,
    selected_cases: list[dict],
    declared_matrix: dict,
    *,
    publication_gate_passed: bool,
    publication_gate_state: str = "final",
) -> dict:
  """Bind the persisted gate to the complete declared selection.

  ``write_outcome_accounting`` knows only newly scheduled work. This final
  pass adds resumed cells and replaces the provisional scheduled-only gate so
  CSV/viewer entry points enforce the same denominator as the runner.
  """
  path = str(report.get("path") or "")
  if not path:
    raise RuntimeError("outcome report has no exact persistence path")
  if publication_gate_state not in _FINAL_GATE_STATES:
    raise ValueError(
        f"unsupported publication gate state: {publication_gate_state}"
    )
  if publication_gate_passed and publication_gate_state != "final":
    raise RuntimeError("only the final publication gate may be opened")
  if publication_gate_state == "summary_pending" and publication_gate_passed:
    raise RuntimeError("the summary-pending gate must remain closed")
  declared_identities = _declared_case_records(selected_cases)
  declared_cases = declared_identities
  declared_attempted = len(declared_identities)
  declared_scored = declared_matrix.get("scored_case_count")
  scheduled_attempted = report.get("attempted")
  scheduled_scored = report.get("scored")
  fully_scored = declared_matrix.get("fully_scored") is True
  identity_certified = declared_matrix.get("certified") is True
  release_certified = (
      declared_matrix.get("release_certified", declared_matrix.get("certified"))
      is True
  )
  publication_compatible = (
      declared_matrix.get(
          "publication_compatible", declared_matrix.get("certified")
      )
      is True
  )
  semantic_input_compatibility_attested = (
      declared_matrix.get(
          "semantic_input_compatibility_attested",
          declared_matrix.get("certified"),
      )
      is True
  )
  scoring_input_compatibility_attested = (
      declared_matrix.get(
          "scoring_input_compatibility_attested",
          declared_matrix.get("certified"),
      )
      is True
  )
  exact_current_input_identity_attested = (
      declared_matrix.get(
          "exact_current_input_identity_attested",
          declared_matrix.get("certified"),
      )
      is True
  )
  mixed_inference_provenance = (
      declared_matrix.get("mixed_inference_provenance") is True
  )
  historical_recheck_publication_compatible = (
      declared_matrix.get("historical_recheck_publication_compatible") is True
  )
  assertion_rechecked_case_count = declared_matrix.get(
      "assertion_rechecked_case_count", 0
  )
  complete_counts = (
      isinstance(scheduled_attempted, int)
      and not isinstance(scheduled_attempted, bool)
      and isinstance(scheduled_scored, int)
      and not isinstance(scheduled_scored, bool)
      and scheduled_attempted >= 0
      and scheduled_scored == scheduled_attempted
      and isinstance(declared_scored, int)
      and not isinstance(declared_scored, bool)
      and declared_attempted > 0
      and declared_scored == declared_attempted
      and fully_scored
      and publication_compatible
  )
  if (
      publication_gate_passed or publication_gate_state == "summary_pending"
  ) and (not complete_counts):
    raise RuntimeError(
        "aggregate publication requires complete scheduled and declared"
        " scored/attempted counts"
    )

  report_path = Path(path)
  eval_dir = str(report_path.parent)
  projection_compatibility = None
  aggregate_artifacts: list[dict[str, str]] = []
  if publication_gate_state == "summary_pending":
    declared_cases = _declared_case_bindings(
        selected_cases, report, eval_dir=eval_dir
    )
    projection_compatibility = _projection_compatibility(declared_cases)

  if publication_gate_passed:
    prefix = "outcome_report."
    suffix = ".json"
    reports = sorted(
        report_path.parent.glob(f"{prefix}*{suffix}"),
        key=lambda candidate: run_timestamp_sort_key(
            candidate.name[len(prefix) : -len(suffix)]
        ),
    )
    if not reports or reports[-1].resolve() != report_path.resolve():
      raise RuntimeError("cannot open a superseded outcome report")
    try:
      with report_path.open(encoding="utf-8") as report_file:
        current = json.load(report_file)
    except (OSError, json.JSONDecodeError) as error:
      raise RuntimeError(
          "summary-pending outcome report could not be read"
      ) from error
    if (
        not isinstance(current, dict)
        or current.get("publication_gate_passed") is not False
        or current.get("publication_gate_state") != "summary_pending"
        or current.get("schema_version") != OUTCOME_SCHEMA_VERSION
    ):
      raise RuntimeError(
          "final publication gate may open only from summary_pending"
      )
    validate_outcome_bindings(
        eval_dir, current, require_aggregate_artifacts=False
    )
    current_identities = [
        {
            "sample_id": case.get("sample_id"),
            "action_model": case.get("action_model"),
            "model_dir": case.get("model_dir"),
        }
        for case in current.get("declared_cases") or []
        if isinstance(case, dict)
    ]
    if current_identities != declared_identities:
      raise RuntimeError("summary-pending declared selection changed")
    declared_cases = current["declared_cases"]
    projection_compatibility = current["projection_compatibility"]
    aggregate_artifacts = _aggregate_artifact_bindings(eval_dir)
  persisted = {key: value for key, value in report.items() if key != "path"}
  persisted.update({
      "schema_version": OUTCOME_SCHEMA_VERSION,
      "scheduled_publication_gate_passed": bool(
          report.get("scheduled_publication_gate_passed")
      ),
      "declared_case_count": len(declared_cases),
      "declared_cases": declared_cases,
      "declared_attempted": declared_attempted,
      "declared_scored": declared_scored,
      "declared_matrix_fully_scored": fully_scored,
      "declared_matrix_identity_certified": identity_certified,
      "declared_matrix_release_certified": release_certified,
      "declared_matrix_publication_compatible": publication_compatible,
      "declared_matrix_semantic_input_compatibility_attested": (
          semantic_input_compatibility_attested
      ),
      "declared_matrix_scoring_input_compatibility_attested": (
          scoring_input_compatibility_attested
      ),
      "declared_matrix_exact_current_input_identity_attested": (
          exact_current_input_identity_attested
      ),
      "declared_matrix_mixed_inference_provenance": mixed_inference_provenance,
      "declared_matrix_historical_recheck_publication_compatible": (
          historical_recheck_publication_compatible
      ),
      "declared_matrix_assertion_rechecked_case_count": (
          assertion_rechecked_case_count
      ),
      "projection_compatibility": projection_compatibility,
      "aggregate_binding_schema_version": (
          _AGGREGATE_BINDING_SCHEMA_VERSION if publication_gate_passed else None
      ),
      "aggregate_artifacts": aggregate_artifacts,
      "publication_gate_passed": bool(publication_gate_passed),
      "publication_gate_state": publication_gate_state,
  })
  _durable_atomic_write_json(path, persisted)
  try:
    with open(path, encoding="utf-8") as report_file:
      readback = json.load(report_file)
  except (OSError, json.JSONDecodeError) as error:
    raise RuntimeError("final outcome report could not be read back") from error
  if readback != persisted:
    raise RuntimeError("final outcome report readback did not match")
  if publication_gate_passed or publication_gate_state == "summary_pending":
    validate_outcome_bindings(
        eval_dir,
        readback,
        require_aggregate_artifacts=publication_gate_passed,
    )
  report.clear()
  report.update(persisted)
  report["path"] = path
  return report
