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

"""Progress events that a run reports to the command that started it."""

from __future__ import annotations

import io
import json
import os  # pylint: disable=unused-import
import time

import pandas as pd

from multiverse.results.accounting import scheduled_case_outcome
from multiverse.results.csv_report import wide_summary_of_results
from multiverse.results.summary import model_statistics
from multiverse.utils.progress_pipe import EVENT_VERSION  # pylint: disable=unused-import
from multiverse.utils.progress_pipe import PROGRESS_FD_ENV  # pylint: disable=unused-import
from multiverse.utils.progress_pipe import ProgressPipe
from multiverse.utils.progress_pipe import reporting as _reporting

# The pipe and its two names above are those of
# `multiverse.utils.progress_pipe`, which a command that does not run an
# evaluation imports without the evaluation code. `os` is not used here any
# more; a test of this module reaches `os.write` through it.

# Name of each check in an event, and its key in the counts of the summary.
SUMMARY_CHECKS = {
    "final_assertion": "assertion",
    "db_state": "dblevel",
    "final_response": "final_response",
    "instruction": "instruction",
}

# Categories of the outcome accounting that are a skipped case.
_SKIP_CATEGORIES = ("security_invalid", "setup_infra", "transient_infra")
_MAX_REASON_CHARACTERS = 80


class ProgressEvents(ProgressPipe):
  """Reports the progress of one run as a JSON object on each line.

  The lines go to the pipe that `multiverse eval` reads for its progress
  display. The evaluation calls these methods from its workers and from its
  result loop. Without that pipe every method returns at once, so a run that
  nobody watches does no extra work.
  """

  def __init__(self, descriptor: int | None = None):
    """Creates a reporter.

    Args:
      descriptor: Write end of the progress pipe, or None to report nothing.
    """
    super().__init__(descriptor)
    self._started_at: dict[tuple[str, str], float] = {}

  @_reporting
  def run_started(
      self,
      *,
      eval_name: str,
      action_models,
      scheduled: int,
      reused: int,
      workers: int,
  ) -> None:
    """Reports that the cases of a run are scheduled and workers start.

    Args:
      eval_name: Name of the run.
      action_models: The action models of the run.
      scheduled: Number of cases this invocation evaluates.
      reused: Number of cases whose results of earlier invocations are kept.
      workers: Number of cases evaluated at the same time.
    """
    self._write(
        "run_started",
        eval_name=str(eval_name),
        action_models=[str(model) for model in action_models],
        scheduled=int(scheduled),
        reused=int(reused),
        workers=int(workers),
    )

  @_reporting
  def case_started(self, sample_id: str, action_model: str) -> None:
    """Reports that a worker took a case."""
    with self._lock:
      self._started_at[(sample_id, action_model)] = time.monotonic()
    self._write("case_started", sample_id=sample_id, action_model=action_model)

  @_reporting
  def case_scoring(self, sample_id: str, action_model: str) -> None:
    """Reports that the agent's part of a case is over and verifiers start."""
    self._write("case_scoring", sample_id=sample_id, action_model=action_model)

  @_reporting
  def case_finished(self, result, scheduled_by_identity: dict) -> None:
    """Reports the published outcome of a case.

    This reads the result file of the case, so it belongs in the result loop
    of the runner and not in a worker.

    Args:
      result: The `WorkerOutcome` of the case.
      scheduled_by_identity: The scheduled case records of the run, by sample
        and action model.
    """
    identity = (result.sample_id, result.action_model)
    with self._lock:
      started_at = self._started_at.pop(identity, None)
    self._write(
        "case_finished",
        sample_id=result.sample_id,
        action_model=result.action_model,
        seconds=(
            None
            if started_at is None
            else round(time.monotonic() - started_at, 1)
        ),
        **case_outcome(scheduled_by_identity[identity]),
    )

  @_reporting
  def notice(self, level: str, text: str) -> None:
    """Reports a message that the user has to see during the run."""
    self._write("notice", level=level, text=text)

  @_reporting
  def run_finished(
      self,
      selected_cases,
      outcome_report: dict,
      declared_matrix: dict,
      summary_csv: str | None = None,
  ) -> None:
    """Reports the counts of the whole run, reused cases included.

    Args:
      selected_cases: Every case of the selection, scheduled or reused.
      outcome_report: The outcome accounting of the scheduled cases.
      declared_matrix: The certification of the whole selection.
      summary_csv: Path of result_summary.csv when the run is complete and
        the summary was published; the pass counts are read from it.
    """
    self._write(
        "run_finished",
        **run_totals(selected_cases, outcome_report, declared_matrix),
        models=(
            None
            if summary_csv is None
            else _summary_counts(summary_csv, selected_cases)
        ),
    )


def case_outcome(task: dict) -> dict:
  """Returns the outcome, pass verdict and checks of one finished case.

  The outcome is the category that the outcome accounting gives the case. A
  scored case gets the verdict that the summary counts for its result file.

  Args:
    task: The scheduled case record, after its result was published.
  """
  case = scheduled_case_outcome(task)
  if case["category"] == "ordinary_model_outcome":
    try:
      with open(case["result_path"], encoding="utf-8") as result_file:
        verdict = result_verdict(json.load(result_file))
    except Exception:  # pylint: disable=broad-exception-caught
      # The case stays scored; only its verdict is not shown.
      verdict = _no_verdict()
    return {"outcome": "scored", **verdict}
  return {
      "outcome": (
          "skipped" if case["category"] in _SKIP_CATEGORIES else "failed"
      ),
      "reason": str(case.get("reason") or "")[:_MAX_REASON_CHARACTERS],
      **_no_verdict(),
  }


def result_verdict(result: dict) -> dict:
  """Returns the pass verdict and the checks of one result.

  There is one definition of a passed case, the one behind "Pass Rate (fully
  scored)" of the end-of-run summary. The result is therefore turned into its
  row of result_summary.csv and counted by the summary itself.

  Args:
    result: The content of a result file.

  Returns:
    `passed`, which is None for a result the summary does not count as fully
    scored, and `checks` with True, False or None (not applicable) for each
    check.
  """
  # The table names a row by its sample and its query, so a query is needed
  # for the row to exist; it has no part in the verdict.
  wide, _ = wide_summary_of_results(pd.DataFrame([{"query": "", **result}]))
  row = pd.read_csv(io.StringIO(wide.to_csv(index=False)))
  statistics = model_statistics(row)
  if len(statistics) != 1:
    return _no_verdict()
  (counts,) = statistics.values()
  if counts["total"] != 1:
    return _no_verdict()
  checks = {}
  for name, key in SUMMARY_CHECKS.items():
    applies = key in counts and counts[key]["total"] == 1
    checks[name] = bool(counts[key]["count"]) if applies else None
  return {"passed": bool(counts["overall_pass"]), "checks": checks}


def _no_verdict() -> dict:
  """The verdict of a case that the summary does not count as scored."""
  return {"passed": None, "checks": dict.fromkeys(SUMMARY_CHECKS)}


def run_totals(
    selected_cases, outcome_report: dict, declared_matrix: dict
) -> dict:
  """Returns the case counts of a whole run from its outcome accounting.

  The outcome report counts the cases this invocation scheduled, and the
  certification of the selection adds the scored cases that were reused.

  Args:
    selected_cases: Every case of the selection, scheduled or reused.
    outcome_report: The outcome accounting of the scheduled cases.
    declared_matrix: The certification of the whole selection.
  """
  declared = len(selected_cases)
  scored = int(declared_matrix.get("scored_case_count") or 0)
  skipped = sum(
      int(outcome_report.get(category) or 0) for category in _SKIP_CATEGORIES
  ) + sum(
      not case.get("scheduled") and case.get("state_at_start") == "skipped"
      for case in selected_cases
  )
  # A case that no worker took has no worker status: it was removed from the
  # queue when the model endpoint stopped answering.
  not_started = sum(
      case.get("category") == "unresolved"
      and case.get("worker_status") == "missing"
      for case in outcome_report.get("cases") or ()
  )
  return {
      "declared": declared,
      "scored": scored,
      "skipped": skipped,
      "failed": max(0, declared - scored - skipped - not_started),
      "not_started": not_started,
  }


def _summary_counts(summary_csv: str, selected_cases) -> list[dict] | None:
  """Returns the counts that the end-of-run summary prints for each model."""
  try:
    statistics = model_statistics(pd.read_csv(summary_csv))
  except Exception:  # pylint: disable=broad-exception-caught
    return None
  action_models = {
      str(case.get("model_dir")): str(case.get("action_model"))
      for case in selected_cases
  }
  return [
      {
          "action_model": action_models.get(model, model),
          "scored": int(counts["total"]),
          "passed": int(counts["overall_pass"]),
          "checks": {
              name: (
                  {
                      "passed": int(counts[key]["count"]),
                      "total": int(counts[key]["total"]),
                  }
                  if key in counts
                  else None
              )
              for name, key in SUMMARY_CHECKS.items()
          },
      }
      for model, counts in statistics.items()
  ]
