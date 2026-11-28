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

"""Reads finished evaluations into the parts of a leaderboard submission."""

from __future__ import annotations

import dataclasses
import glob
import json
import os
import re
import subprocess
from typing import Any
from typing import Callable

from multiverse import config
from multiverse.leaderboard import submission_format as fmt
from multiverse.results import paths as result_paths
from multiverse.results import run_layout

# The settings every case of a submission must share, and where a result file
# records each: (field of the submission, identity record, key path).
_SHARED_SETTINGS = (
    ("api_version", "multiverse_inference_identity", ("tool_version",)),
    ("agent", "multiverse_inference_identity", ("agent",)),
    ("harness", "multiverse_inference_identity", ("harness",)),
    ("action_model", "multiverse_inference_identity", ("action_model",)),
    (
        "resolved_model_name",
        "multiverse_inference_identity",
        ("resolved_model_name",),
    ),
    (
        "user_simulator_model",
        "multiverse_inference_identity",
        ("user_simulator_model",),
    ),
    (
        "max_model_calls_allowed",
        "multiverse_inference_identity",
        ("max_model_calls_allowed",),
    ),
    ("verifier_model", "multiverse_scoring_identity", ("verifier_model",)),
    (
        "verifier_votes",
        "multiverse_scoring_identity",
        ("scoring_semantics", "verifier_votes"),
    ),
)
# A setting every case must share that a result file records outside its
# identity records: where the developer instructions went.
_SHARED_RUN_FIELDS = ("developer_instruction_placement",)
_TOKEN_FIELDS = (
    "input_tokens",
    "uncached_input_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "output_tokens",
    "reasoning_tokens",
    "total_tokens",
)
_SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL", re.I)
# How an outcome report names a case that reached a score, and an invocation
# that ran the model for a case.
_SCORED_CATEGORY = "ordinary_model_outcome"
_FRESH_INFERENCE = "fresh_inference"
# How an outcome report names a case that ended as skipped. A case under any
# other name, such as `unresolved`, did not end: the invocation stopped before
# it was started or finished, and it is no attempt.
_SKIPPED_CATEGORIES = ("security_invalid", "setup_infra", "transient_infra")


@dataclasses.dataclass
class Collected:
  """What the evaluations of one submission hold."""

  tasks: dict[str, dict] = dataclasses.field(default_factory=dict)
  members: dict[str, bytes] = dataclasses.field(default_factory=dict)
  datasets: dict[str, str] = dataclasses.field(default_factory=dict)
  settings: dict[str, set] = dataclasses.field(default_factory=dict)
  model_call_timeouts: set = dataclasses.field(default_factory=set)
  # The settings of the action model, as canonical JSON text, with the number
  # of cases that ran under each.
  model_settings: dict[str, int] = dataclasses.field(default_factory=dict)
  commits: set = dataclasses.field(default_factory=set)
  # Model files of the submitter's own that an invocation ran with and that no
  # commit holds, as paths in the repository.
  new_model_files: set = dataclasses.field(default_factory=set)
  dirty: bool = False
  completed_at: str = ""
  token_usage: dict[str, int] | None = None
  token_usage_cases: int = 0
  dropped: dict[str, int] = dataclasses.field(default_factory=dict)
  errors: list[str] = dataclasses.field(default_factory=list)
  warnings: list[str] = dataclasses.field(default_factory=list)


def _dig(record: dict, name: str, path: tuple[str, ...]) -> Any:
  value = record.get(name)
  for key in path:
    value = value.get(key) if isinstance(value, dict) else None
  return value


def _read_json(path: str) -> Any:
  with open(path, encoding="utf-8") as handle:
    return json.load(handle)


def _outcome_reports(eval_dir: str) -> list[dict]:
  """Return the readable outcome reports of an evaluation, one per invocation."""
  reports = []
  pattern = os.path.join(glob.escape(eval_dir), "outcome_report.*.json")
  for path in sorted(glob.glob(pattern)):
    try:
      report = _read_json(path)
    except (OSError, ValueError):
      continue
    if isinstance(report, dict):
      reports.append(report)
  return reports


def _attempted_cases(
    reports: list[dict], model_dir: str
) -> dict[str, list[tuple[str, bool]]]:
  """Map each sample to the invocations that attempted it: (run_ts, scored).

  An invocation that reached a score without running the model again, by
  scoring a stored trajectory, made no attempt and is left out. So is a case
  that the invocation did not bring to an end, for example because it stopped
  before the case was started.
  """
  attempted: dict[str, list[tuple[str, bool]]] = {}
  for report in reports:
    run_ts = str(report.get("run_ts"))
    modes = {}
    declared = report.get("declared_cases")
    for case in declared if isinstance(declared, list) else []:
      if isinstance(case, dict) and case.get("model_dir") == model_dir:
        modes[case.get("sample_id")] = case.get("execution_mode")
    cases = report.get("cases")
    for case in cases if isinstance(cases, list) else []:
      if not isinstance(case, dict) or case.get("model_dir") != model_dir:
        continue
      sample = case.get("sample_id")
      scored = case.get("category") == _SCORED_CATEGORY
      if not scored and case.get("category") not in _SKIPPED_CATEGORIES:
        continue
      if scored and modes.get(sample) not in (None, _FRESH_INFERENCE):
        continue
      attempted.setdefault(str(sample), []).append((run_ts, scored))
  return attempted


def _is_scored(record: Any) -> bool:
  return (
      isinstance(record, dict)
      and not record.get("skipped")
      and isinstance(record.get("final_assertion_outcome"), bool)
  )


def count_attempts(
    versions: tuple[str, ...],
    newest: dict,
    attempted: list[tuple[str, bool]],
) -> dict[str, int]:
  """Count how often a case reached a score and how often it was skipped.

  `versions` are the result files of the case, newest first, with `newest`
  the content of the first, and `attempted` is what the outcome reports say
  about the case. Two files with the same trajectory are one attempt that was
  scored twice, and a file with a trajectory that was scored later is that
  attempt before its score. An attempt whose result file is gone, as after
  `--force`, is counted from the outcome report of its invocation.
  """
  scored_records, unscored_records, skipped, seen = [], [], 0, set()
  for at, path in enumerate(versions):
    seen.add(str(result_paths.split_result_filename(os.path.basename(path))[1]))
    record = newest
    if at:
      try:
        record = _read_json(path)
      except (OSError, ValueError, RecursionError):
        record = None
    if _is_scored(record):
      scored_records.append(record)
    elif (
        isinstance(record, dict)
        and not record.get("skipped")
        and record.get("model_logs")
    ):
      unscored_records.append(record)
    else:
      skipped += 1
  scored = len(scored_records)
  if scored > 1 or unscored_records:
    trajectory = lambda record: fmt.sha256_hex(
        fmt.canonical_json(record.get("model_logs"))
    )
    with_score = {trajectory(record) for record in scored_records}
    scored = len(with_score)
    # A run that ended without a score and was not scored later.
    skipped += len(
        {trajectory(record) for record in unscored_records} - with_score
    )
  for run_ts, was_scored in attempted:
    if run_ts in seen:
      continue
    scored += was_scored
    skipped += not was_scored
  return {"scored": scored, "skipped": skipped}


def _recorded_hashes(reports: list[dict]) -> dict[str, str]:
  """Map each result file an outcome report names to its recorded sha256."""
  recorded: dict[str, tuple[tuple, str]] = {}
  for report in reports:
    order = result_paths.run_timestamp_sort_key(report.get("run_ts"))
    cases = report.get("declared_cases")
    for case in cases if isinstance(cases, list) else []:
      artifact = case.get("result_artifact") if isinstance(case, dict) else None
      if not isinstance(artifact, dict):
        continue
      name, digest = artifact.get("identifier"), artifact.get("sha256")
      if isinstance(name, str) and isinstance(digest, str):
        if name not in recorded or recorded[name][0] < order:
          recorded[name] = (order, digest)
  return {name: digest for name, (_, digest) in recorded.items()}


def _invocations(eval_dir: str) -> dict[str, dict]:
  """Map each invocation of an evaluation (by run_ts) to its settings.

  Reads the index of the evaluation (`run_metadata.json`) and the snapshot
  each invocation wrote (`run_metadata.<run_ts>.json`).
  """
  metadata = _read_json(os.path.join(eval_dir, "run_metadata.json"))
  runs = metadata.get("runs") if isinstance(metadata, dict) else None
  runs = runs if isinstance(runs, list) and runs else [metadata]
  found = {str(run.get("run_ts")): run for run in runs if isinstance(run, dict)}
  prefix = os.path.join(glob.escape(eval_dir), "run_metadata.")
  for path in glob.glob(prefix + "*.json"):
    run_ts = os.path.basename(path)[len("run_metadata.") : -len(".json")]
    if run_ts in found:
      continue
    try:
      snapshot = _read_json(path)
    except (OSError, ValueError):
      continue
    if isinstance(snapshot, dict):
      found[run_ts] = snapshot
  return found


def serving_record(invocation: dict, model_name: Any) -> dict:
  """Return what an invocation records about the serving of a model.

  An invocation that reaches a vLLM endpoint records, for each endpoint and
  each model it serves (`vllm_routing.endpoints[].served_models`, by served
  model name), the `max_model_len` the server reports and the serving settings
  the model configuration declares. Returns an empty record where the
  invocation records none for the model.
  """
  routing = invocation.get("vllm_routing")
  endpoints = routing.get("endpoints") if isinstance(routing, dict) else None
  for endpoint in endpoints if isinstance(endpoints, list) else []:
    served = (
        endpoint.get("served_models") if isinstance(endpoint, dict) else None
    )
    record = served.get(model_name) if isinstance(served, dict) else None
    if isinstance(record, dict):
      return record
  return {}


def served_context_window(invocation: dict, model_name: Any) -> int | None:
  """Return the context window a model server reported for a model, if any."""
  length = serving_record(invocation, model_name).get("max_model_len")
  return length if type(length) is int and length > 0 else None


def serving_settings(invocation: dict, model_name: Any) -> dict:
  """Return the declared serving settings of a model that have a value."""
  record = serving_record(invocation, model_name)
  return {
      field: record[field]
      for field in fmt.SERVING_FIELDS
      if record.get(field) is not None
  }


def _model_folders(eval_dir: str) -> dict[str, dict[str, tuple[str, ...]]]:
  """Map each model folder of an evaluation to its result files.

  The files of a sample are in order, the newest first.
  """
  folders = {}
  for name in sorted(os.listdir(eval_dir)):
    path = os.path.join(eval_dir, name)
    if os.path.isdir(path):
      versions = result_paths.result_versions_in_dir(path)
      if versions:
        folders[name] = versions
  return folders


def as_json_text(text: str) -> bytes:
  """Return a string as it appears inside the JSON of an archive member."""
  return json.dumps(text, ensure_ascii=True)[1:-1].encode("ascii")


def sensitive_strings() -> dict[str, bytes]:
  """Return strings of this machine that must not reach a public archive.

  Each is given as it would appear inside the JSON text that is searched, so
  a backslash, a quote or a character outside ASCII in it is found too.
  """
  found = {}
  home = os.path.expanduser("~")
  if len(home) > 4:
    found["the home directory of this machine"] = as_json_text(home)
  for name, value in os.environ.items():
    if _SECRET_NAME.search(name) and len(value) >= 16:
      found[f"the value of the environment variable {name}"] = as_json_text(
          value
      )
  return found


def _add_usage(collected: Collected, record: dict) -> None:
  usage = record.get("agent_token_usage")
  if not isinstance(usage, dict):
    return
  collected.token_usage_cases += 1
  totals = collected.token_usage or {}
  for field in _TOKEN_FIELDS:
    if type(usage.get(field)) is int:
      totals[field] = totals.get(field, 0) + usage[field]
  collected.token_usage = totals


def collect_evaluation(
    eval_dir: str,
    reference: dict,
    collected: Collected,
    *,
    action_model: str | None = None,
    sensitive: dict[str, bytes] | None = None,
    progress: Callable[[str], None] | None = None,
) -> str | None:
  """Add one finished evaluation to `collected`; return its task setting.

  Problems are appended to `collected.errors`. They name the evaluation, so a
  reader can tell which of the four to repair.
  """
  # The name of the run: `debug-run`, or `qwen3.5-0.8b/ST` for a task setting
  # saved in the folder of its evaluation.
  label = run_layout.run_name(eval_dir, config.RESULTS_DIR)
  errors: list[str] = []

  def fail(message: str) -> None:
    collected.errors.append(f"{label}: {message}")

  try:
    invocations = _invocations(eval_dir)
  except (OSError, ValueError):
    fail("no readable run_metadata.json; is this an evaluation folder?")
    return None
  folders = _model_folders(eval_dir)
  if action_model is not None:
    folders = {
        name: files
        for name, files in folders.items()
        if name == action_model or _folder_model(files) == action_model
    }
  if len(folders) != 1:
    fail(
        "expected the results of one model, found"
        f" {len(folders)} ({', '.join(folders) or 'none'}); select one with"
        " --action_model"
    )
    return None
  ((model_dir, versions),) = folders.items()
  latest = {sample: paths[0] for sample, paths in versions.items()}
  reports = _outcome_reports(eval_dir)
  recorded = _recorded_hashes(reports)
  attempted = _attempted_cases(reports, model_dir)
  hashes = {
      dataset["sha256"]: name for name, dataset in reference["datasets"].items()
  }
  setting = None
  counts = {"unreadable": 0, "old_format": 0, "not_scored": 0, "changed": 0}
  examples: dict[str, str] = {}

  def count(kind: str, sample: str) -> None:
    counts[kind] += 1
    examples.setdefault(kind, sample)

  for at, (sample_id, path) in enumerate(sorted(latest.items()), start=1):
    if progress is not None and at % 25 == 0:
      progress(f"{label}: read {at} of {len(latest)} cases")
    task_id = fmt.task_id_of(sample_id)
    if task_id is None:
      errors.append(f"{sample_id}: not a sample of the dataset")
      continue
    try:
      with open(path, "rb") as handle:
        raw = handle.read()
      record = json.loads(raw)
      if not isinstance(record, dict):
        raise ValueError
    except (OSError, ValueError, RecursionError):
      count("unreadable", sample_id)
      continue
    identifier = f"{model_dir}/{os.path.basename(path)}"
    if identifier in recorded and recorded[identifier] != fmt.sha256_hex(raw):
      count("changed", sample_id)
      continue
    version = record.get("schema_version")
    if type(version) is not int or version != fmt.RESULT_SCHEMA_VERSION:
      count("old_format", sample_id)
      continue
    digest = _dig(record, "multiverse_inference_identity", ("dataset_sha256",))
    if digest not in hashes:
      errors.append(
          f"{sample_id}: the task file of the run is not a released file of"
          f" {reference['release']}"
      )
      continue
    if setting is None:
      setting = hashes[digest]
    elif hashes[digest] != setting:
      errors.append(f"{sample_id}: belongs to {hashes[digest]}, not {setting}")
      continue
    for name, identity, key_path in _SHARED_SETTINGS:
      value = _dig(record, identity, key_path)
      collected.settings.setdefault(name, set()).add(
          json.dumps(value, sort_keys=True)
      )
    collected.settings.setdefault("developer_instruction_placement", set()).add(
        json.dumps(record.get("developer_instruction_placement"))
    )
    if record.get("skipped"):
      # The archive does not carry `skipped`, so the check of the member
      # below cannot see it.
      count("not_scored", sample_id)
      continue
    run_ts = result_paths.split_result_filename(os.path.basename(path))[1]
    invocation = invocations.get(str(run_ts))
    member_record = fmt.trajectory_record(
        record, task_id, setting, collected.dropped
    )
    if invocation is not None:
      # How the model was served is recorded by the invocation, not by the
      # result file: it joins the settings of the action model of the case.
      member_record["action_model_behavior"].update(
          serving_settings(
              invocation, member_record["action_model_behavior"].get("name")
          )
      )
    member = fmt.canonical_json(member_record)
    try:
      entry = fmt.task_entry(member_record, setting, member)
    except fmt.SubmissionError:
      count("not_scored", sample_id)
      continue
    if task_id in collected.tasks:
      errors.append(f"{sample_id}: the task is in two of the evaluations")
      continue
    for what, needle in (sensitive or {}).items():
      if needle in member:
        errors.append(f"{sample_id}: the trajectory contains {what}")
    limit = fmt.model_call_timeout_of(record)
    if limit is None:
      errors.append(
          f"{sample_id}: model_call_timeout_seconds is not a limit on a"
          " model request"
      )
      continue
    collected.model_call_timeouts.add(limit)
    settings = fmt.canonical_json(member_record["action_model_behavior"])
    settings = settings.decode("ascii")
    collected.model_settings[settings] = (
        collected.model_settings.get(settings, 0) + 1
    )
    entry["attempts"] = count_attempts(
        versions[sample_id], record, attempted.get(sample_id, [])
    )
    collected.tasks[task_id] = entry
    collected.members[task_id] = member
    _add_usage(collected, record)
    scored_at = str(record.get("scored_at") or "")
    collected.completed_at = max(collected.completed_at, scored_at)
    if invocation is None:
      # Without its invocation, the code that produced the case is unknown.
      errors.append(
          f"{sample_id}: written by an invocation ({run_ts}) that the"
          " evaluation's run metadata does not list"
      )
    else:
      if isinstance(invocation.get("git_commit"), str):
        collected.commits.add(invocation["git_commit"])
      else:
        errors.append(f"{sample_id}: its invocation recorded no code commit")
      collected.dirty = (
          collected.dirty or invocation.get("git_dirty") is not False
      )
      # A new model file does not make a run dirty, and no commit holds it.
      new_model_files = invocation.get("git_new_model_files")
      if isinstance(new_model_files, list):
        collected.new_model_files.update(
            path for path in new_model_files if path and isinstance(path, str)
        )
      settings = member_record["action_model_behavior"]
      served = served_context_window(invocation, settings.get("name"))
      if served is not None and served != settings.get("context_window"):
        errors.append(
            f"{sample_id}: the model server reported a context window of"
            f" {served} tokens, and the model configuration declares"
            f" {settings.get('context_window')}; declare the window the"
            " server serves"
        )

  messages = {
      "unreadable": "cannot be read as result files",
      "old_format": (
          "were written by a version of the code without `schema_version`;"
          " run them again with the current code"
      ),
      "not_scored": (
          "are not scored (skipped, or a check has no verdict); resume the"
          " evaluation until every case is scored"
      ),
      "changed": "differ from the files their outcome report recorded",
  }
  for kind, number in counts.items():
    if number:
      fail(f"{number} cases {messages[kind]} (for example {examples[kind]})")
  for message in errors[:10]:
    fail(message)
  if len(errors) > 10:
    fail(f"... and {len(errors) - 10} more problems")
  if setting is None:
    return None
  if setting in collected.datasets:
    fail(f"a second evaluation of {setting}; give one evaluation per setting")
    return setting
  collected.datasets[setting] = reference["datasets"][setting]["sha256"]
  return setting


def _folder_model(files: dict[str, tuple[str, ...]]) -> str | None:
  """Return the action model of a model folder, from one of its result files."""
  for versions in files.values():
    try:
      record = _read_json(versions[0])
    except (OSError, ValueError):
      return None
    return _dig(record, "multiverse_inference_identity", ("action_model",))
  return None


def shared_settings(collected: Collected) -> dict[str, Any]:
  """Return the settings all cases share; report any that differ."""
  shared = {}
  names = [name for name, _, _ in _SHARED_SETTINGS] + list(_SHARED_RUN_FIELDS)
  for name in names:
    values = sorted(collected.settings.get(name, ()))
    if len(values) != 1:
      collected.errors.append(
          f"the cases do not share one {name}: found"
          f" {', '.join(values) or 'none'}"
      )
      continue
    shared[name] = json.loads(values[0])
  return shared


def changed_paths(
    repository: str, commits: list[str], upstream: str = "origin/main"
) -> list[str] | None:
  """List the paths in which the commits of a run differ from the public code.

  Returns None when this checkout does not have the commits or the upstream
  branch, so the difference cannot be determined here.
  """
  paths = set()
  for commit in commits:
    try:
      base = subprocess.run(
          ["git", "-C", repository, "merge-base", commit, upstream],
          check=True,
          capture_output=True,
          text=True,
      ).stdout.strip()
      listed = subprocess.run(
          ["git", "-C", repository, "diff", "--name-only", base, commit],
          check=True,
          capture_output=True,
          text=True,
      ).stdout
    except (OSError, subprocess.CalledProcessError):
      return None
    paths.update(line for line in listed.splitlines() if line)
  return sorted(paths)
