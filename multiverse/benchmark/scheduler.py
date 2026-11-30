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

"""Build the exact sample/model worklist for one benchmark invocation.

This module owns resume, ``--force``, and ``--force_score`` semantics.  It
does not execute work: the runner supplies the resulting ``ScheduledTask``
objects to workers and later publishes the associated case records.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
import tempfile
from typing import Callable
from typing import Mapping
from typing import Optional

from multiverse.benchmark.run_plan import RunPlan
from multiverse.exceptions import DISPOSITION_RECORD_FIELDS
from multiverse.exceptions import EvaluationDisposition
from multiverse.exceptions import parse_snapshot_failure_scope
from multiverse.model_registry.model_config import get_provider_for_model_ref
from multiverse.results.contamination_canary import CONTAMINATION_CANARY_FIELD
from multiverse.results.contamination_canary import task_contamination_canary
from multiverse.results.inference_identity import get_inference_identity
from multiverse.results.inference_identity import get_scoring_identity
from multiverse.results.inference_identity import sample_input_digests
from multiverse.results.inference_identity import SCORING_IDENTITY_FIELD
from multiverse.results.paths import clean_sample_id
from multiverse.results.paths import result_filename
from multiverse.results.paths import result_versions_in_dir
from multiverse.results.paths import wipe_sample_results
from multiverse.results.persistence import read_result_artifact
from multiverse.results.publication import PublicationPlan
from multiverse.results.state import classify_result_state
from multiverse.schema.task_schema import normalize_task
from multiverse.verification.result_preparation import filter_result_payload
from multiverse.verification.result_preparation import prepare_inference_inputs
from multiverse.verification.result_preparation import rehydrate_scoring_context
from multiverse.verification.result_preparation import ScoringContextError
from multiverse.verification.score_outputs import VERIFIER_OUTPUT_KEYS
from multiverse.verification.scoring import validate_scoring_stamp

SourceIdentityValidation = tuple[bool, str] | tuple[bool, str, dict | None]
ScoringIdentityValidation = tuple[bool, str, bool]


@dataclasses.dataclass(frozen=True)
class ScheduledTask:
  """One sample/model unit that a benchmark worker must execute or score."""

  sample_file: str
  sample_index: int
  sample_id: str
  agent: str
  action_model: str
  user_simulator_model: str
  image_name: str
  eval_name: str
  verifier_model: Optional[str]
  do_inference: bool
  source_result_path: Optional[str]
  publication: PublicationPlan
  recheck_assertion: bool = False
  # One-based position in the complete declared sample/model selection, not
  # merely this invocation's resume subset. Curator cadence must remain stable
  # when earlier scored cases are skipped on a later invocation.
  selection_ordinal: int = 0
  inference_identity: Optional[dict] = None
  scoring_identity: Optional[dict] = None
  reuse_verifier_votes: bool = False
  source_result_sha256: Optional[str] = None


@dataclasses.dataclass(frozen=True)
class Schedule:
  """Worker inputs and mutable publication records for one invocation."""

  tasks: tuple[ScheduledTask, ...]
  cases: tuple[dict, ...]
  selected_cases: tuple[dict, ...]
  skipped_count: int


def decide_actions(
    result_state: Optional[str],
    force: bool,
    force_score: bool,
) -> tuple[bool, bool]:
  """Return ``(do_inference, do_score)`` for persisted state and CLI flags.

  ``result_state`` is ``None``, ``inputs_only``, ``scored``, or ``skipped``.
  A forced run repeats both phases. A force-score run patches and re-rates a
  copied scoreable inference record. An ordinary run fills the first missing
  phase and otherwise resumes without work.
  """
  if force:
    return (True, True)
  if force_score:
    if result_state in ("inputs_only", "scored"):
      return (False, True)
    return (False, False)
  if result_state is None:
    return (True, True)
  if result_state == "inputs_only":
    return (False, True)
  return (False, False)


def _sample_identity(sample_file: str, fallback_index: int) -> tuple[str, int]:
  with open(sample_file, "r", encoding="utf-8") as sample_stream:
    sample = normalize_task(json.load(sample_stream))
  sample_id = clean_sample_id(
      str(sample.get("sample_id") or sample.get("task_id") or "")
  )
  try:
    sample_index = int(sample_id.split("_", 1)[0])
  except (ValueError, IndexError):
    sample_index = fallback_index
  return sample_id, sample_index


def _sample_contamination_canary(sample_file: str) -> Optional[str]:
  """Return the canary that published results of this sample carry."""
  with open(sample_file, "r", encoding="utf-8") as sample_stream:
    return task_contamination_canary(json.load(sample_stream))


def _safe_path_part(value: str) -> str:
  return re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-")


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


def validate_score_source(
    payload: dict, expected: dict
) -> ScoringIdentityValidation:
  """Verify a completed score against the requested scoring settings."""
  actual = get_scoring_identity(payload)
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


def _existing_result_state(
    result_path: Optional[str],
    *,
    expected_sample_id: str,
    expected_model_name: str,
) -> tuple[Optional[str], Optional[dict], Optional[str]]:
  if not result_path:
    return None, None, None
  try:
    raw, payload = read_result_artifact(result_path)
  except (OSError, RuntimeError):
    return None, None, None
  if (
      payload.get("sample_id") != expected_sample_id
      or payload.get("model_name") != expected_model_name
  ):
    return None, payload, None
  return (
      classify_result_state(payload),
      payload,
      hashlib.sha256(raw).hexdigest(),
  )


def _vote_source_for_resume(
    paths: tuple[str, ...],
    source: dict,
    source_digest: str,
    expected_inference: dict,
    expected_scoring: dict,
    sample_file: str,
    contamination_canary: str | None,
) -> tuple[str, str, int] | None:
  """Return the exact ballot source, its file digest, and the number to reuse."""
  ballots = source.get("verifier_votes")
  semantics = expected_scoring.get("scoring_semantics")
  if not isinstance(ballots, list) or not isinstance(semantics, dict):
    return None
  target = semantics.get("number_of_verifier_votes")
  if {len(ballots), target} != {1, 3}:
    return None
  previous_settings = {
      **expected_scoring,
      "scoring_semantics": {
          **semantics,
          "number_of_verifier_votes": len(ballots),
      },
  }
  if (
      get_inference_identity(source) != expected_inference
      or not validate_score_source(source, previous_settings)[0]
  ):
    return None

  # A one-vote projection retains the exact file hash of its three-vote
  # parent. An independently rescored attempt has no such link.
  parent_digest = source.get("verifier_vote_source_sha256")
  if (
      target == 3
      and isinstance(parent_digest, str)
      and re.fullmatch(r"[0-9a-f]{64}", parent_digest)
  ):
    for path in paths[1:]:
      try:
        raw, parent = read_result_artifact(path)
      except (OSError, RuntimeError):
        continue
      if hashlib.sha256(raw).hexdigest() != parent_digest:
        continue
      if (
          validate_score_source(parent, expected_scoring)[0]
          and parent["verifier_votes"][:1] == ballots
          and _same_vote_inputs(
              parent,
              source,
              sample_file,
              expected_scoring["sample_scoring_sha256"],
              contamination_canary,
          )
      ):
        return path, parent_digest, 3
      break
  return paths[0], source_digest, 1


def _same_vote_inputs(
    parent: dict,
    projection: dict,
    sample_file: str,
    scoring_digest: str,
    contamination_canary: str | None,
) -> bool:
  """Check that a projected ballot still belongs to the same inference."""

  def first_fallback(payload):
    passes = payload.get("verifier_context_fallback", {}).get("passes", [])
    return [record for record in passes if record["voter_id"] == 1]

  if first_fallback(parent) != first_fallback(projection) or parent.get(
      "final_assertion_verdict"
  ) != projection.get("final_assertion_verdict"):
    return False
  ignored = {*VERIFIER_OUTPUT_KEYS, SCORING_IDENTITY_FIELD}
  before = {k: v for k, v in parent.items() if k not in ignored}
  after = {k: v for k, v in projection.items() if k not in ignored}
  if before == after:
    return True
  # Older results can omit derived inputs. Reproduce what scoring a copy
  # restored from the task and raw trajectory, then compare every field.
  try:
    rehydrate_scoring_context(
        before,
        sample_file,
        authoritative=True,
        expected_sample_scoring_sha256=scoring_digest,
    )
    prepare_inference_inputs(before)
  except (ScoringContextError, TypeError, ValueError, KeyError):
    return False
  if contamination_canary:
    before[CONTAMINATION_CANARY_FIELD] = contamination_canary
  return filter_result_payload(before) == after


def _state_fetch_failure_fingerprint(payload: object) -> tuple | None:
  """Return bounded evidence for one retryable DB-snapshot failure."""
  if not isinstance(payload, dict) or payload.get("skipped") is not True:
    return None
  disposition = EvaluationDisposition.from_mapping(
      payload.get("failure_disposition")
  )
  if disposition is None:
    return None
  if (
      disposition.disposition != "transient_infra"
      or disposition.error_kind != "state_fetch_transport"
      or disposition.phase != "state_fetch"
      or parse_snapshot_failure_scope(disposition.failure_scope) is None
      or disposition.failure_subtype is None
  ):
    return None
  return tuple(
      getattr(disposition, field) for field in DISPOSITION_RECORD_FIELDS
  )


def _repeated_state_fetch_failure(
    paths: tuple[str, ...],
    *,
    expected_inference_identity: dict | None,
) -> bool:
  """Whether two separate compatible runs failed the same snapshot read."""
  if not isinstance(expected_inference_identity, dict):
    return False
  paths = paths[:2]
  if len(paths) < 2:
    return False
  payloads = []
  try:
    for path in paths:
      with open(path, "r", encoding="utf-8") as result_stream:
        payload = json.load(result_stream)
      if not isinstance(payload, dict):
        return False
      payloads.append(payload)
  except (json.JSONDecodeError, OSError):
    return False
  if any(
      get_inference_identity(payload) != expected_inference_identity
      for payload in payloads
  ):
    return False
  fingerprints = [
      _state_fetch_failure_fingerprint(payload) for payload in payloads
  ]
  return fingerprints[0] is not None and fingerprints[0] == fingerprints[1]


def _normalize_source_validation(
    validation: SourceIdentityValidation,
) -> tuple[bool, str, dict | None]:
  """Normalize validators while requiring identity evidence on success.

  A two-field result is valid for a failure because it only explains why a
  source cannot be reused. A successful validation must also return the exact
  source identity so score-only work cannot be mislabeled with this run's
  current identity.
  """
  if not isinstance(validation, tuple) or len(validation) not in (2, 3):
    raise RuntimeError("source identity validator returned an invalid shape")
  attested = bool(validation[0])
  reason = str(validation[1] or "")
  identity = validation[2] if len(validation) == 3 else None
  if attested and not isinstance(identity, dict):
    return False, "source validator omitted the attested identity", None
  return attested, reason, identity


def build_schedule(
    sample_files: list[str],
    plan: RunPlan,
    *,
    resolved_model_names: Mapping[str, str],
    results_dir: str,
    stage_run_root: str,
    run_timestamp: str,
    force: bool,
    force_score: bool,
    limit: Optional[int],
    inference_identities: Optional[Mapping[str, dict]] = None,
    scoring_identities: Optional[Mapping[str, dict]] = None,
    resume_source_validator: Optional[
        Callable[[str, str, str], SourceIdentityValidation]
    ] = None,
    semantic_source_validator: Optional[Callable[[str, str], bool]] = None,
    scoring_source_validator: Optional[
        Callable[[str, str, str], ScoringIdentityValidation]
    ] = None,
    output: Callable[[str], None] = print,
) -> Schedule:
  """Resolve resume state and create private staging for scheduled cases."""
  active_source_validator = resume_source_validator

  tasks: list[ScheduledTask] = []
  cases: list[dict] = []
  selected_cases: list[dict] = []
  skipped_count = 0
  # The result files of the run are in its folder, indexed once.
  result_dir = os.path.join(results_dir, plan.eval_name)
  versions = result_versions_in_dir(result_dir)

  for queue_index, sample_file in enumerate(sample_files):
    if limit is not None and queue_index >= limit:
      output(f"🛑 Sample limit of {limit} reached. Skipping further samples.")
      break

    sample_id, sample_index = _sample_identity(sample_file, queue_index)
    sample_inference_sha256, sample_scoring_sha256 = sample_input_digests(
        sample_file
    )
    contamination_canary = _sample_contamination_canary(sample_file)
    for action_model in plan.action_models:
      resolved_model_name = resolved_model_names[action_model]
      inference_identity = (
          {
              **inference_identities.get(action_model, {}),
              "sample_inference_sha256": sample_inference_sha256,
          }
          if inference_identities is not None
          else None
      )
      scoring_identity = (
          {
              **scoring_identities.get(action_model, {}),
              "sample_scoring_sha256": sample_scoring_sha256,
          }
          if scoring_identities is not None
          else None
      )

      if force:
        removed = wipe_sample_results(result_dir, sample_id)
        versions.pop(sample_id, None)
        if removed:
          output(
              f"🧹 --force: wiped {removed} result file(s) for sample"
              f" {sample_id} / {action_model}"
          )

      sample_versions = versions.get(sample_id, ())
      source_result = next(iter(sample_versions), None)
      result_state, existing, source_digest = _existing_result_state(
          source_result,
          expected_sample_id=sample_id,
          expected_model_name=resolved_model_name,
      )
      if (
          not force
          and result_state is None
          and _repeated_state_fetch_failure(
              sample_versions,
              expected_inference_identity=inference_identity,
          )
      ):
        # One retry still admits a recovered transport hiccup. The second
        # identical failure, produced by another invocation with the same
        # code/sample/runtime identity, is stable evidence that this snapshot
        # is not recoverable by endlessly re-running the model trajectory.
        result_state = "skipped"
      source_input_identity_attested = False
      source_identity_rejection = None
      source_inference_identity = None
      source_semantic_input_attested = False
      vote_source = None
      source_scoring_input_attested = False
      source_scoring_identity_rejection = None
      if source_result and result_state in ("inputs_only", "scored"):
        if force_score:
          # Assertion rechecks intentionally do not compare the source
          # result's inference inputs with the current task. Retain the exact
          # identity that is present, however, so the worker and publisher can
          # prove the private copy still describes the source selected here. A
          # source result without an identity remains explicitly identityless.
          stored_identity = get_inference_identity(existing)
          if isinstance(stored_identity, dict):
            source_inference_identity = stored_identity
        elif active_source_validator is not None:
          (
              source_input_identity_attested,
              source_identity_rejection,
              source_inference_identity,
          ) = _normalize_source_validation(
              active_source_validator(source_result, action_model, sample_file)
          )
        if not force_score and not source_input_identity_attested:
          source_identity_rejection = (
              source_identity_rejection
              or "the source result has no attested inference identity"
          )
          result_state = None
        elif not force_score and semantic_source_validator is not None:
          source_semantic_input_attested = semantic_source_validator(
              source_result, sample_file
          )
      if (
          source_result
          and result_state == "scored"
          and source_input_identity_attested
          and scoring_source_validator is not None
      ):
        (
            source_scoring_input_attested,
            source_scoring_identity_rejection,
            _scoring_identity_present,
        ) = scoring_source_validator(source_result, action_model, sample_file)
        if not source_scoring_input_attested:
          # The inference is still current, so rerate it instead of paying for
          # another model trajectory. This also rerates a score that carries
          # no host-owned scoring identity.
          result_state = "inputs_only"
          if scoring_identity is not None:
            vote_source = _vote_source_for_resume(
                sample_versions,
                existing,
                source_digest,
                source_inference_identity,
                scoring_identity,
                sample_file,
                contamination_canary,
            )
      if source_result and result_state is None and not force_score:
        if source_identity_rejection is not None:
          output(
              f"🔄 Re-running sample {sample_index} ({sample_id}) and model"
              f" {action_model} (incompatible resume source:"
              f" {source_identity_rejection})"
          )
        elif existing is None:
          output(
              f"🔄 Re-running sample {sample_index} ({sample_id}) and model"
              f" {action_model} (Corrupted or unreadable result)"
          )
        else:
          reason = (
              existing.get("skip_kind")
              or existing.get("termination_reason")
              or "skipped"
          )
          output(
              f"🔄 Re-running sample {sample_index} ({sample_id}) and model"
              f" {action_model} (previous result: {reason})"
          )

      do_inference, do_score = decide_actions(
          result_state,
          force=force,
          force_score=force_score,
      )
      recheck_assertion = force_score and do_score and not do_inference
      if force_score and not recheck_assertion:
        reason = "missing" if source_result is None else "not scoreable"
        if isinstance(existing, dict):
          reason = (
              existing.get("skip_kind")
              or existing.get("termination_reason")
              or "not scoreable"
          )
        output(
            f"⏩ --force_score: ignoring sample {sample_index} ({sample_id})"
            f" and model {action_model} ({reason})"
        )
        skipped_count += 1
        continue
      if recheck_assertion:
        # Keep the source's stored identity (including one with a different
        # schema version) as evidence. Do not replace it with the current
        # task/runtime identity.
        inference_identity = source_inference_identity
      elif not do_inference and isinstance(source_inference_identity, dict):
        # Score the exact identity read and validated from the existing
        # inference. Never restamp it as if it came from this invocation's
        # current runtime image or host source.
        inference_identity = source_inference_identity
      selected_case = {
          "sample_file": sample_file,
          "sample_id": sample_id,
          "action_model": action_model,
          # The records name the resolved model `model_dir`.
          "model_dir": resolved_model_name,
          "harness": plan.harness,
          "agent": plan.agent,
          "state_at_start": result_state or "retry_required",
          "scheduled": bool(do_inference or do_score),
          "do_inference": do_inference,
          "do_score": do_score,
          "result_path_at_start": source_result,
          "source_input_identity_attested": source_input_identity_attested,
          "source_semantic_input_attested": source_semantic_input_attested,
          "source_scoring_input_attested": source_scoring_input_attested,
          "source_scoring_identity_rejection": (
              source_scoring_identity_rejection
          ),
          "selection_ordinal": len(selected_cases) + 1,
      }
      if recheck_assertion:
        selected_case["recheck_assertion"] = True
      selected_cases.append(selected_case)
      if recheck_assertion:
        if not source_result:
          raise RuntimeError(
              "--force_score scheduled scoring without an exact source result"
          )
        output(
            "🎯 --force_score: copying"
            f" {os.path.basename(source_result)}, running the current"
            " assertion, and rescoring the copy"
        )

      if not (do_inference or do_score):
        output(
            f"⏩ Skipping sample {sample_index} ({sample_id}) and model"
            f" {action_model} ({result_state or 'missing'})"
        )
        skipped_count += 1
        continue

      if force and result_state == "skipped":
        output(
            f"🔄 Re-running skipped sample {sample_index}"
            f" ({sample_id}) and model {action_model}"
        )
      elif vote_source is not None:
        source_result, _, reused = vote_source
        target = scoring_identity["scoring_semantics"][
            "number_of_verifier_votes"
        ]
        action = {
            (1, 1): "Reusing vote 1. No new verifier calls.",
            (1, 3): "Reusing vote 1. Running votes 2 and 3.",
            (3, 3): "Restoring all 3 saved votes. No new verifier calls.",
        }[reused, target]
        output(f"Scoring {sample_id}: {action}")
      elif do_score and not do_inference:
        output(
            f"🎯 Scoring sample {sample_index} ({sample_id}) and model"
            f" {action_model} (rater: {plan.verifier_model})"
        )

      output(
          f"📝 Scheduling task for sample {sample_index}"
          f" (inference={do_inference}, score={do_score}):\n"
          f"    Agent: {plan.agent}\n"
          f"    Action Model: {action_model}\n"
          f"    User Simulator Model: {plan.user_simulator_model}\n"
          f"    Verifier Model: {plan.verifier_model}\n"
          f"    Eval Name: {plan.eval_name}\n"
      )

      stage_dir = tempfile.mkdtemp(
          prefix=(
              f"{_safe_path_part(resolved_model_name)}-"
              f"{_safe_path_part(sample_id)}-"
          ),
          dir=stage_run_root,
      )
      stage_results_dir = os.path.join(stage_dir, "results")
      stage_log_dir = os.path.join(stage_dir, "logs")
      os.makedirs(stage_results_dir, mode=0o700)
      os.makedirs(stage_log_dir, mode=0o700)
      filename = result_filename(sample_id, run_timestamp)
      publication = PublicationPlan(
          stage_dir=stage_dir,
          stage_results_dir=stage_results_dir,
          stage_log_dir=stage_log_dir,
          stage_result_path=os.path.join(
              stage_results_dir, plan.eval_name, filename
          ),
          final_result_path=os.path.join(result_dir, filename),
      )
      tasks.append(
          ScheduledTask(
              sample_file=sample_file,
              sample_index=sample_index,
              sample_id=sample_id,
              agent=plan.agent,
              action_model=action_model,
              user_simulator_model=plan.user_simulator_model,
              image_name=plan.image_name,
              eval_name=plan.eval_name,
              verifier_model=plan.verifier_model,
              do_inference=do_inference,
              source_result_path=None if do_inference else source_result,
              reuse_verifier_votes=vote_source is not None,
              source_result_sha256=vote_source[1] if vote_source else None,
              publication=publication,
              recheck_assertion=recheck_assertion,
              selection_ordinal=selected_case["selection_ordinal"],
              inference_identity=inference_identity,
              scoring_identity=scoring_identity,
          )
      )
      case = {
          "eval_name": plan.eval_name,
          "sample_file": sample_file,
          "sample_id": sample_id,
          "sample_index": sample_index,
          "action_model": action_model,
          "model_dir": resolved_model_name,
          "verifier_model": plan.verifier_model,
          "verifier_provider": get_provider_for_model_ref(plan.verifier_model),
          "harness": plan.harness,
          "agent": plan.agent,
          "do_inference": do_inference,
          "inference_identity": inference_identity,
          "scoring_identity": scoring_identity,
          "publication": publication,
          "selection_ordinal": selected_case["selection_ordinal"],
      }
      if vote_source is not None:
        case["reuse_verifier_votes"] = True
      if recheck_assertion:
        case["recheck_assertion"] = True
      if contamination_canary is not None:
        # Publication metadata of the host. It stays in this host-side case
        # record for the publication step; a worker's ScheduledTask does not
        # carry it.
        case[CONTAMINATION_CANARY_FIELD] = contamination_canary
      cases.append(case)

  return Schedule(
      tasks=tuple(tasks),
      cases=tuple(cases),
      selected_cases=tuple(selected_cases),
      skipped_count=skipped_count,
  )


__all__ = [
    "Schedule",
    "ScheduledTask",
    "build_schedule",
    "decide_actions",
]
