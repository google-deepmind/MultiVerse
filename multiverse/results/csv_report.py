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

"""Builds the CSV reports of an evaluation from its result files."""

import argparse
import json
import os
from pathlib import Path
import uuid

import numpy as np
import pandas as pd

from multiverse.config import RESULTS_DIR
from multiverse.exceptions import DISPOSITION_RECORD_FIELDS
from multiverse.results.accounting import OUTCOME_SCHEMA_VERSION
from multiverse.results.accounting import validate_outcome_bindings
from multiverse.results.paths import run_timestamp_sort_key
from multiverse.results.persistence import atomic_write_json
from multiverse.verification.score_outputs import AUTORATER_DIMS
from multiverse.verification.verdicts import dblevel_outcome_from_result
from multiverse.verification.verdicts import inspection_outcome_from_result
from multiverse.verification.verdicts import rubrics_outcome_from_result


class AggregateBlockedError(RuntimeError):
  """The latest outcome report did not certify an aggregate for this run.

  This is the state of a run in which some case is not scored. Whoever
  publishes an aggregate must stop here. A reader may still show the result
  files that exist, as long as it writes no summary and says that the run is
  incomplete. `report_name` and `report` are the outcome report that blocked.
  """

  def __init__(self, message: str, *, report_name: str, report: dict):
    super().__init__(message)
    self.report_name = report_name
    self.report = report


def _tri_state(parse):
  """Wrap a verdict parser for DataFrame.apply: NaN for missing text AND for
  text with no recognizable verdict (excluded from denominators), True/False
  only for an actual verdict."""

  def apply_fn(x):
    if pd.isna(x):
      return np.nan
    outcome = parse(x)
    return np.nan if outcome is None else outcome

  return apply_fn


def list_json_files(directory_path) -> list[str]:
  """Newest result file per sample, recursively (latest-run-wins).

  Results are stamped per run as `<sample>.<run_ts>.json` (see
  multiverse.verification.scoring); a re-run adds a sibling file instead of
  overwriting. For each (model dir, sample) keep only the newest run;
  un-timestamped `<sample>.json` files count as oldest.
  Only JSON objects carrying a non-empty ``sample_id`` that agrees with the
  result filename are admitted.  Eval-level reports and other JSON artifacts
  therefore cannot become phantom samples merely because their names happen
  to resemble a timestamped result.  A malformed JSON file in the canonical
  ``<eval>/<model>/<sample>.json`` position is retained so aggregate
  generation can surface it as a visible skipped row.
  """
  from multiverse.results.paths import split_result_filename

  root = Path(directory_path)
  best: dict[tuple[str, str], tuple[str, str]] = {}
  for file_path in root.rglob("*.json"):
    # A hermes self-improving run defaults its persistent skills pool to
    # <eval>/hermes_skills/, so the pool's .usage.json and
    # .curator_backups/<ts>/manifest.json sit inside the results tree. They
    # are NOT per-sample results — skip the whole subtree so they don't
    # become phantom rows / inject spurious columns (the count also grows as
    # the curator writes more backups).
    if "hermes_skills" in file_path.parts:
      continue
    try:
      relative_parts = file_path.relative_to(root).parts
    except ValueError:
      continue
    # Canonical sample results are exactly <eval>/<model>/<sample>.json.
    # This structural boundary rejects eval-level reports and nested harness
    # state before opening potentially large JSON artifacts.
    if len(relative_parts) != 2:
      continue
    parsed = split_result_filename(file_path.name)
    if not parsed:
      continue
    sample, ts = parsed
    key = (str(file_path.parent), sample)
    stamp = ts or ""
    cur = best.get(key)
    if cur is None or stamp >= cur[0]:
      best[key] = (stamp, str(file_path))

  admitted = []
  for (_, sample), (_, path) in best.items():
    file_path = Path(path)
    try:
      with file_path.open(encoding="utf-8") as file:
        payload = json.load(file)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
      # A corrupt file in the exact model/sample position is still a sample
      # candidate. generate_csv turns it into a visible skipped skeleton.
      admitted.append(path)
      continue
    payload_sample = (
        payload.get("sample_id") if isinstance(payload, dict) else None
    )
    if (
        isinstance(payload_sample, str)
        and payload_sample.strip()
        and payload_sample == sample
    ):
      admitted.append(path)
  return admitted


def _latest_outcome_report(
    directory_path: str,
) -> tuple[Path, dict] | None:
  prefix = "outcome_report."
  suffix = ".json"
  reports = sorted(
      Path(directory_path).glob(f"{prefix}*{suffix}"),
      key=lambda path: run_timestamp_sort_key(
          path.name[len(prefix) : -len(suffix)]
      ),
  )
  if not reports:
    return None
  latest = reports[-1]
  try:
    with latest.open(encoding="utf-8") as file:
      report = json.load(file)
  except (OSError, json.JSONDecodeError) as error:
    raise RuntimeError(
        f"latest outcome report is unreadable: {latest.name}: {error}"
    ) from error
  if not isinstance(report, dict):
    raise RuntimeError(
        f"latest outcome report has invalid shape: {latest.name}"
    )
  return latest, report


def _validate_outcome_report(
    directory_path: str,
    latest: Path,
    report: dict,
    *,
    require_aggregate_artifacts: bool,
) -> list[str]:
  attempted = report.get("attempted")
  scored = report.get("scored")
  declared_attempted = report.get("declared_attempted")
  declared_scored = report.get("declared_scored")
  declared_cases = report.get("declared_cases")
  if (
      not isinstance(attempted, int)
      or isinstance(attempted, bool)
      or not isinstance(scored, int)
      or isinstance(scored, bool)
      or attempted < 0
      or scored != attempted
      or not isinstance(declared_attempted, int)
      or isinstance(declared_attempted, bool)
      or not isinstance(declared_scored, int)
      or isinstance(declared_scored, bool)
      or declared_attempted <= 0
      or declared_scored != declared_attempted
      or report.get("declared_matrix_fully_scored") is not True
      or not isinstance(declared_cases, list)
      or report.get("declared_case_count") != len(declared_cases)
      or declared_attempted != len(declared_cases)
  ):
    raise RuntimeError(
        f"latest outcome report has incomplete accounting: {latest.name}"
    )
  identities = [
      (
          str(case.get("model_dir") or ""),
          str(case.get("sample_id") or ""),
      )
      for case in declared_cases
      if isinstance(case, dict)
  ]
  if (
      len(identities) != len(declared_cases)
      or any(not all(identity) for identity in identities)
      or len(set(identities)) != len(identities)
  ):
    raise RuntimeError(
        f"latest outcome report has invalid declared cases: {latest.name}"
    )
  return validate_outcome_bindings(
      directory_path,
      report,
      require_aggregate_artifacts=require_aggregate_artifacts,
  )


def _bound_paths_for_gate(
    eval_dir: str, outcome_gate_path: Path | None
) -> list[str] | None:
  """Result paths bound by the gate, or None when there is no gate."""
  if outcome_gate_path is None:
    return None
  try:
    with outcome_gate_path.open(encoding="utf-8") as gate_file:
      report = json.load(gate_file)
  except (OSError, json.JSONDecodeError) as error:
    raise RuntimeError("outcome gate became unreadable") from error
  if not isinstance(report, dict) or report.get("schema_version") != (
      OUTCOME_SCHEMA_VERSION
  ):
    raise RuntimeError("outcome gate has an unsupported schema")
  return validate_outcome_bindings(
      eval_dir,
      report,
      require_aggregate_artifacts=(
          report.get("publication_gate_state") == "final"
      ),
  )


def require_latest_outcome_gate(directory_path: str) -> Path | None:
  """Reject incomplete aggregation and return its latest gate dependency.

  A result tree without an outcome report remains readable. Once an eval has
  an outcome report, every entry point (runner, direct CSV generation, and
  viewer regeneration) must honor the newest gate rather than silently
  rebuilding an aggregate from the surviving JSON files.
  """
  loaded = _latest_outcome_report(directory_path)
  if loaded is None:
    return None
  latest, report = loaded
  if report.get("schema_version") != OUTCOME_SCHEMA_VERSION:
    raise RuntimeError(
        f"latest outcome report has unsupported schema: {latest.name}"
    )
  if report.get("publication_gate_passed") is not True:
    attempted = report.get("attempted", "?")
    scored = report.get("scored", "?")
    raise AggregateBlockedError(
        "aggregate publication is blocked by the latest outcome report"
        f" ({latest.name}, scored/attempted={scored}/{attempted})",
        report_name=latest.name,
        report=report,
    )
  if report.get("publication_gate_state") != "final":
    raise RuntimeError(f"latest outcome report is not final: {latest.name}")
  _validate_outcome_report(
      directory_path,
      latest,
      report,
      require_aggregate_artifacts=True,
  )
  return latest


def require_summary_pending_outcome_gate(
    directory_path: str,
    expected_gate_path: str,
) -> Path:
  """Validate the runner-owned closed gate used to stage one summary."""
  loaded = _latest_outcome_report(directory_path)
  if loaded is None:
    raise RuntimeError("summary publication requires an outcome report")
  latest, report = loaded
  if latest.resolve() != Path(expected_gate_path).resolve():
    raise RuntimeError("summary publication gate was superseded")
  if (
      report.get("schema_version") != OUTCOME_SCHEMA_VERSION
      or report.get("publication_gate_passed") is not False
      or report.get("publication_gate_state") != "summary_pending"
  ):
    raise RuntimeError("summary publication requires a closed pending gate")
  _validate_outcome_report(
      directory_path,
      latest,
      report,
      require_aggregate_artifacts=False,
  )
  return latest


def _atomic_write_csv(result: pd.DataFrame, output_path: str) -> None:
  """Durably replace one CSV without exposing a partially written file."""
  output_path = os.path.abspath(output_path)
  output_dir = os.path.dirname(output_path)
  os.makedirs(output_dir, exist_ok=True)
  temporary = f"{output_path}.tmp.{os.getpid()}.{uuid.uuid4().hex}"
  try:
    with open(temporary, "x", encoding="utf-8", newline="") as csv_file:
      result.to_csv(csv_file, index=False)
      csv_file.flush()
      os.fsync(csv_file.fileno())
    os.replace(temporary, output_path)
    directory_descriptor = os.open(
        output_dir,
        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
    )
    try:
      os.fsync(directory_descriptor)
    finally:
      os.close(directory_descriptor)
  finally:
    try:
      os.unlink(temporary)
    except FileNotFoundError:
      pass


def _majority_outcome_from_votes(votes, dimension):
  """Return the strict majority outcome of one dimension's votes.

  Used for a result that carries ``autorater_votes`` without the scalar
  majority field of the dimension. The votes are the primary evidence there;
  a tie or malformed/missing evidence remains unknown.
  """
  if not isinstance(votes, list):
    return np.nan
  outcomes = []
  for vote in votes:
    if not isinstance(vote, dict):
      continue
    dimension_vote = vote.get(dimension)
    if not isinstance(dimension_vote, dict):
      continue
    outcome = dimension_vote.get("outcome")
    if isinstance(outcome, bool):
      outcomes.append(outcome)
  if not outcomes:
    return np.nan
  true_count = sum(outcomes)
  if true_count * 2 == len(outcomes):
    return np.nan
  return true_count * 2 > len(outcomes)


def _python_bool(value):
  """Return a JSON-safe Boolean, or None for missing/non-Boolean values."""
  if isinstance(value, (bool, np.bool_)):
    return bool(value)
  return None


def _write_scoring_disagreement_ledger(
    eval_name: str, eval_dir: str, records: pd.DataFrame
) -> None:
  """Persist exact cross-dimension disagreements beside the CSV summary."""
  entries = []
  category_counts = {
      "hard_fail_db_pass": 0,
      "hard_pass_db_fail": 0,
      "hard_db_pass_rubrics_fail": 0,
      "hard_db_pass_inspection_fail": 0,
  }
  for _, record in records.iterrows():
    if _python_bool(record.get("skipped")) is True:
      continue
    hard = _python_bool(record.get("final_assertion_outcome"))
    dblevel = _python_bool(record.get("autorater_dblevel_outcome"))
    rubrics = _python_bool(record.get("autorater_rubrics_outcome"))
    inspection = _python_bool(record.get("autorater_inspection_outcome"))
    disagreements = []
    if hard is False and dblevel is True:
      disagreements.append("hard_fail_db_pass")
    elif hard is True and dblevel is False:
      disagreements.append("hard_pass_db_fail")
    if hard is True and dblevel is True and rubrics is False:
      disagreements.append("hard_db_pass_rubrics_fail")
    if hard is True and dblevel is True and inspection is False:
      disagreements.append("hard_db_pass_inspection_fail")
    if not disagreements:
      continue
    for category in disagreements:
      category_counts[category] += 1
    entries.append({
        "sample_id": str(record.get("sample_id") or ""),
        "model_name": str(record.get("model_name") or ""),
        "disagreements": disagreements,
        "outcomes": {
            "hard_assertion": hard,
            "dblevel": dblevel,
            "rubrics": rubrics,
            "inspection": inspection,
        },
    })
  entries.sort(key=lambda item: (item["model_name"], item["sample_id"]))
  atomic_write_json(
      os.path.join(eval_dir, "scoring_disagreements.json"),
      {
          "schema_version": 1,
          "evaluation": eval_name,
          "source_result_count": len(records),
          "disagreement_record_count": len(entries),
          "category_counts": category_counts,
          "records": entries,
      },
  )


def generate_csv(
    eval_name: str, force: bool = False, eval_dir: str | None = None
) -> pd.DataFrame:
  """Generate/refresh one eval's CSV summary.

  ``eval_dir``, when given, is the exact directory to read from and write
  to -- required for callers (the viewer) that accept an explicit results
  directory rather than a name resolved under the configured ``RESULTS_DIR``.
  Without it, ``eval_name`` alone determines the path.
  """
  eval_dir = eval_dir or f"{RESULTS_DIR}/{eval_name}"
  if require_latest_outcome_gate(eval_dir) is not None:
    # A final gate binds the exact aggregate bytes. Regenerating first and
    # validating afterward can corrupt a certified run even when the
    # post-write check correctly rejects the new bytes. Treat the certified
    # artifacts as immutable and read them directly.
    result = pd.read_csv(os.path.join(eval_dir, "result_summary.csv"))
    require_latest_outcome_gate(eval_dir)
    print("CSV summary is final and certified; regeneration is disabled")
    return result
  return _generate_csv(
      eval_name,
      force=force,
      outcome_gate_path=None,
      eval_dir=eval_dir,
  )


def build_unpublished_summary(eval_dir: str) -> pd.DataFrame:
  """Summarize the result files of a run without writing anything.

  For readers of a run whose aggregate is blocked (AggregateBlockedError). The
  frame has the columns of result_summary.csv and covers only the result
  files that exist; it is never saved, so it cannot be taken for the
  certified summary of a complete run.
  """
  paths = list_json_files(eval_dir)
  built = _build_wide_summary(paths, eval_dir) if paths else None
  if built is None:
    return pd.DataFrame()
  return built[0]


def generate_csv_for_pending_gate(
    eval_name: str,
    expected_gate_path: str,
    eval_dir: str | None = None,
) -> pd.DataFrame:
  """Publish a fresh CSV while the runner's exact aggregate gate is closed."""
  eval_dir = eval_dir or f"{RESULTS_DIR}/{eval_name}"
  outcome_gate_path = require_summary_pending_outcome_gate(
      eval_dir, expected_gate_path
  )
  result = _generate_csv(
      eval_name,
      force=True,
      outcome_gate_path=outcome_gate_path,
      eval_dir=eval_dir,
  )
  # A newer runner may have closed a different gate while pandas was working.
  # Re-check both the exact report and every declared result before allowing
  # the caller to perform the final closed -> open transition.
  require_summary_pending_outcome_gate(eval_dir, expected_gate_path)
  return result


def _generate_csv(
    eval_name: str,
    *,
    force: bool,
    outcome_gate_path: Path | None,
    eval_dir: str | None = None,
) -> pd.DataFrame:
  eval_dir = eval_dir or f"{RESULTS_DIR}/{eval_name}"
  paths = _bound_paths_for_gate(eval_dir, outcome_gate_path)
  if paths is None:
    paths = list_json_files(eval_dir)

  # Skip the expensive rebuild (read every JSON + pandas pivot) when the
  # existing summary is already newer than every input JSON. This is the
  # common case when relaunching the viewer on a finished run. mtime-based,
  # so a *deleted* sample won't invalidate it — delete result_summary.csv to
  # force a full regen if you remove samples. `force` (viewer's --regenerate)
  # bypasses this entirely and always rebuilds, and so does a summary built
  # for an outcome gate.
  output_path = f"{eval_dir}/result_summary.csv"
  ledger_path = f"{eval_dir}/scoring_disagreements.json"
  if (
      not force
      and outcome_gate_path is None
      and paths
      and os.path.exists(output_path)
      and os.path.exists(ledger_path)
  ):
    summary_mtime_ns = min(
        os.stat(output_path).st_mtime_ns,
        os.stat(ledger_path).st_mtime_ns,
    )
    if all(os.stat(path).st_mtime_ns <= summary_mtime_ns for path in paths):
      print(f"CSV summary up-to-date, skipping regeneration: {output_path}")
      return pd.read_csv(output_path)

  _warn_models_outside_summary(eval_dir, paths)
  built = _build_wide_summary(paths, eval_dir)
  if built is None:
    return pd.DataFrame()
  result, df = built
  _atomic_write_csv(result, output_path)
  _write_scoring_disagreement_ledger(eval_name, eval_dir, df)
  print(f"CSV summary saved to: {output_path}")
  return result


def _model_dirs_with_results(eval_dir: str) -> set[str]:
  """Names of model folders that hold at least one sample result file."""
  from multiverse.results.paths import split_result_filename

  names: set[str] = set()
  try:
    entries = list(os.scandir(eval_dir))
  except OSError:
    return names
  for entry in entries:
    if not entry.is_dir() or entry.name == "hermes_skills":
      continue
    try:
      children = os.listdir(entry.path)
    except OSError:
      continue
    if any(split_result_filename(child) for child in children):
      names.add(entry.name)
  return names


def _warn_models_outside_summary(eval_dir: str, paths: list[str]) -> None:
  """Say so when result_summary.csv leaves out models that have results.

  A gated summary covers exactly the declared cases of the latest invocation.
  After a resume pass for one model, the CSV therefore holds only that model
  even though every earlier model's results are still in the eval directory.
  Readers of the CSV or of the log tail would take it for the whole matrix.
  """
  summarized = {Path(path).parent.name for path in paths}
  missing = sorted(_model_dirs_with_results(eval_dir) - summarized)
  if not missing:
    return
  print(
      f"WARNING: result_summary.csv covers {len(summarized)} model(s), but"
      f" {len(missing)} other model(s) have results in {eval_dir}:"
      f" {', '.join(missing)}."
      " The summary reflects only the latest invocation; run"
      " `python -m multiverse.results.csv_report <eval_name> --all_models`"
      " for a summary of every model."
  )


def generate_full_csv(
    eval_name: str, eval_dir: str | None = None
) -> pd.DataFrame:
  """Write ``result_summary_all_models.csv`` with the newest result per model.

  Unlike ``result_summary.csv`` this is not tied to an outcome gate and is
  never read back by the runner, so it can span several invocations. It makes
  no completeness claim: it summarizes whatever results are on disk now.
  """
  eval_dir = eval_dir or f"{RESULTS_DIR}/{eval_name}"
  built = _build_wide_summary(list_json_files(eval_dir), eval_dir)
  if built is None:
    return pd.DataFrame()
  result, _ = built
  output_path = f"{eval_dir}/result_summary_all_models.csv"
  _atomic_write_csv(result, output_path)
  print(f"All-models CSV summary saved to: {output_path}")
  return result


def _build_wide_summary(
    paths: list[str], eval_dir: str
) -> tuple[pd.DataFrame, pd.DataFrame] | None:
  """Build the wide per-sample table and the raw frame it was pivoted from."""
  from multiverse.results.paths import split_result_filename

  all_logs = []
  for json_file in paths:
    try:
      with open(json_file) as f:
        data_file = json.load(f)
        all_logs.append(data_file)
    except (OSError, json.JSONDecodeError) as e:
      # An unreadable result must stay VISIBLE: silently dropping the row
      # removes the sample from every denominator, quietly inflating pass
      # rates (crash-corrupted files skew toward failures). Emit a skeleton
      # row marked skipped so it shows up in the summary instead.
      print(f"WARNING: unreadable result file {json_file}: {e}")
      parsed = split_result_filename(Path(json_file).name)
      all_logs.append({
          "sample_id": parsed[0] if parsed else Path(json_file).stem,
          "model_name": Path(json_file).parent.name,
          "skipped": True,
          "skip_reason": f"unreadable result file: {e}",
      })

  print(f"Found {len(all_logs)} logs")
  df = pd.DataFrame(all_logs)

  if df.empty:
    print(f"Warning: No evaluation logs found in {eval_dir}")
    print("Skipping CSV generation.")
    return None
  return wide_summary_of_results(df)


def wide_summary_of_results(
    df: pd.DataFrame,
) -> tuple[pd.DataFrame, pd.DataFrame]:
  """Returns the wide per-sample table of results and the frame behind it.

  `df` has one row for each result file and is not empty. The outcome and
  status columns of the summary are added to it before it is pivoted to one
  row for each sample with the columns of each model.
  """

  # Active outcome columns are derived with the SAME verdict parsers the
  # scorer uses (multiverse.verification.verdicts) — tri-state semantics throughout: a
  # recognized verdict maps to True/False; missing OR unparseable rater text
  # stays NaN so summarize_results excludes the row from that dimension's
  # denominator instead of counting it as a failure.
  #
  # The stored outcome (written at scoring time) wins for every dimension:
  # under majority voting the stored value is the aggregated verdict while
  # the stored result text is one representative pass's rationale, so
  # re-parsing the text must never override it. A row without a stored
  # outcome is recomputed from its votes and then from the rater text.
  # Inspection and rubrics fields will not exist when the sample has no golden
  # answer / no developer instructions.
  def _stored_outcome_wins(dim, parser):
    result_col = f"autorater_{dim}_result"
    outcome_col = f"autorater_{dim}_outcome"
    if result_col in df.columns:
      recomputed = df[result_col].apply(_tri_state(parser))
    else:
      recomputed = pd.Series(np.nan, index=df.index)
    if "autorater_votes" in df.columns:
      from_votes = df["autorater_votes"].apply(
          lambda votes: _majority_outcome_from_votes(votes, dim)
      )
      recomputed = from_votes.fillna(recomputed)
    if outcome_col in df.columns:
      df[outcome_col] = df[outcome_col].fillna(recomputed)
    else:
      df[outcome_col] = recomputed

  _stored_outcome_wins("dblevel", dblevel_outcome_from_result)
  _stored_outcome_wins("inspection", inspection_outcome_from_result)
  _stored_outcome_wins("rubrics", rubrics_outcome_from_result)

  # Vote tallies: "<votes agreeing with the majority>/<total parseable
  # votes>" per dimension (e.g. "2/3" = a split verdict worth inspecting),
  # derived from the autorater_votes list majority-voting scoring writes.
  # NaN for rows without a votes list.
  def _vote_tally_fn(dim):
    def apply_fn(votes):
      if not isinstance(votes, list) or not votes:
        return np.nan
      outcomes = [
          v[dim].get("outcome")
          for v in votes
          if isinstance(v, dict) and isinstance(v.get(dim), dict)
      ]
      outcomes = [o for o in outcomes if o is not None]
      if not outcomes:
        return np.nan
      majority = sum(1 for o in outcomes if o) * 2 > len(outcomes)
      agree = sum(1 for o in outcomes if o == majority)
      return f"{agree}/{len(outcomes)}"

    return apply_fn

  report_dims = list(AUTORATER_DIMS)
  for _dim in report_dims:
    if "autorater_votes" in df.columns:
      df[f"autorater_{_dim}_votes"] = df["autorater_votes"].apply(
          _vote_tally_fn(_dim)
      )
    else:
      df[f"autorater_{_dim}_votes"] = np.nan

  # Scoring persists one completion-status mapping per result:
  #   {"dblevel": "scored", "rubrics": "not_applicable", ...}
  # Flatten it for the wide CSV.  Scalar status columns are directly
  # inspectable and avoid relying on pandas' representation of dict cells.
  dimension_status = (
      df["autorater_dimension_status"]
      if "autorater_dimension_status" in df.columns
      else pd.Series(None, index=df.index)
  )
  for _dim in report_dims:
    df[f"autorater_{_dim}_status"] = dimension_status.apply(
        lambda statuses, dim=_dim: (
            statuses.get(dim) if isinstance(statuses, dict) else np.nan
        )
    )
  if "autorater_dimension_status" in df.columns:
    df["autorater_dimension_status"] = dimension_status.apply(
        lambda statuses: (
            json.dumps(statuses, sort_keys=True)
            if isinstance(statuses, dict)
            else np.nan
        )
    )

  # Ensure skipped/skip_reason columns exist for skeleton results
  if "skipped" not in df.columns:
    df["skipped"] = False
  else:
    df["skipped"] = df["skipped"].fillna(False)
  if "skip_reason" not in df.columns:
    df["skip_reason"] = None

  failure_disposition = (
      df["failure_disposition"]
      if "failure_disposition" in df.columns
      else pd.Series(None, index=df.index)
  )
  for field in DISPOSITION_RECORD_FIELDS:
    df[f"failure_disposition_{field}"] = failure_disposition.apply(
        lambda record, key=field: (
            record.get(key) if isinstance(record, dict) else np.nan
        )
    )
  if "failure_disposition" in df.columns:
    df["failure_disposition"] = failure_disposition.apply(
        lambda record: (
            json.dumps(record, sort_keys=True)
            if isinstance(record, dict)
            else np.nan
        )
    )

  id_cols = ["sample_id", "query"]
  value_cols = [
      "skipped",
      "skip_kind",
      "skip_reason",
      "failure_disposition",
      *(f"failure_disposition_{field}" for field in DISPOSITION_RECORD_FIELDS),
      "termination_reason",
      "termination_error",
      # Preserve the rater, user simulator model, and scoring timestamp.
      "verifier_model",
      "user_simulator_model",
      "scored_at",
      "autorater_dimension_status",
      "setup_errors",
      "final_assertion_outcome",
      "final_assertion_errors",
      "autorater_dblevel_outcome",
      "autorater_dblevel_result",
      "autorater_dblevel_error",
      "autorater_dblevel_votes",
      "autorater_dblevel_status",
      "autorater_inspection_outcome",
      "autorater_inspection_result",
      "autorater_inspection_error",
      "autorater_inspection_votes",
      "autorater_inspection_status",
      "autorater_rubrics_outcome",
      "autorater_rubrics_result",
      "autorater_rubrics_error",
      "autorater_rubrics_votes",
      "autorater_rubrics_status",
      "assertion_code",
      "assertion_failing_line",
      "reference_response",
  ]
  # Filter to only columns that exist in the DataFrame
  value_cols = [c for c in value_cols if c in df.columns]
  df2 = df.copy()

  # Unify id_cols per sample_id so skeleton results (which may have an empty
  # query) don't create duplicate pivot rows.  For each sample_id, pick the
  # first non-empty value for query.
  # Warn if non-empty query values disagree across models for the same sample
  if "query" in df2.columns:
    non_empty = (
        df2[df2["query"].notna() & (df2["query"] != "")]
        .groupby("sample_id")["query"]
        .nunique()
    )
    conflicts = non_empty[non_empty > 1]
    if len(conflicts) > 0:
      print(
          f"WARNING: {len(conflicts)} sample(s) have conflicting 'query' values"
          " across models:"
      )
      for sid in conflicts.index[:5]:
        vals = df2[df2["sample_id"] == sid]["query"].unique().tolist()
        print(f"  {sid}: {vals}")
      if len(conflicts) > 5:
        print(f"  ... and {len(conflicts) - 5} more")

  # Unify id_cols per sample_id so skeleton results (which may have empty
  # values) don't create duplicate pivot rows.
  for col in id_cols:
    if col in df2.columns and col != "sample_id":
      best = df2.groupby("sample_id")[col].first()
      df2[col] = df2["sample_id"].map(best)

  # Fill NaN values in id_cols to prevent pivot_table from dropping rows
  # (pivot_table drops rows with NaN in index columns by default)
  for col in id_cols:
    if col in df2.columns:
      df2[col] = df2[col].fillna("")
  if "model_name" in df2.columns:
    df2["model_prefix"] = df2["model_name"]
  else:
    df2["model_prefix"] = "unknown_model"

  pivot = df2.pivot_table(
      index=id_cols, columns="model_prefix", values=value_cols, aggfunc="first"
  )

  # preserve the model order as it appears in the columns
  if len(pivot.columns.names) > 1:
    model_names = list(dict.fromkeys(pivot.columns.get_level_values(1)))
  else:
    model_names = ["unknown_model"]

  # build desired (value, model) tuples in model-major order, keep only existing combos
  desired = [(val, m) for m in model_names for val in value_cols]
  existing = [t for t in desired if t in pivot.columns]

  # reorder and flatten to "model_colname"
  pivot = pivot.reindex(columns=existing)
  pivot.columns = [f"{m}_{v}" for v, m in pivot.columns]

  return pivot.reset_index(), df  # final wide dataframe


def main():
  parser = argparse.ArgumentParser(
      description="Generate a CSV summary from MultiVerse evaluation results."
  )
  parser.add_argument("eval_name", help="Name of the evaluation run")
  parser.add_argument(
      "--all_models",
      action="store_true",
      help=(
          "Write result_summary_all_models.csv with the newest result of every"
          " model on disk, instead of the gated result_summary.csv."
      ),
  )
  args = parser.parse_args()
  if args.all_models:
    generate_full_csv(args.eval_name)
  else:
    generate_csv(args.eval_name)


if __name__ == "__main__":
  main()
