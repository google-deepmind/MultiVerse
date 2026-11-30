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

"""What a command knows from the progress events of the process it started.

`EvaluationProgress` is the state of one `multiverse eval` call and
`SubmissionProgress` the state of one `multiverse submit` call.
"""

from __future__ import annotations

import collections
import dataclasses

# Version of the event lines this module reads. The processes that write them
# take the same number from `multiverse.utils.progress_pipe`; this package
# does not import the evaluation code, and a test compares the two.
EVENT_VERSION = 1

# The checks of a case, in the order they are shown.
CHECKS = ("final_assertion", "db_state", "final_response", "instruction")

# Number of finished cases that are kept for the "Finished" table.
RECENT_CASES = 5

# Exit status of a runner that ended because the model endpoint stopped
# answering, as in `multiverse_cli.runtime`.
_ENDPOINT_UNREACHABLE_EXIT_CODE = 74


@dataclasses.dataclass(frozen=True)
class CallInfo:
  """What stays the same during one `multiverse eval` call."""

  eval_name: str | None
  action_model: str
  dataset: str
  harness: str | None
  log_path: str
  command: str
  # The address of the result viewer of the call, or None without one.
  viewer_address: str | None = None
  # The --output folder of the call, or None for the default one.
  output: str | None = None


@dataclasses.dataclass
class RunningCase:
  """A case that a worker took and has not finished."""

  sample_id: str
  action_model: str
  started_at: float
  verifying: bool = False


@dataclasses.dataclass
class FinishedCase:
  """A case whose outcome the runner reported."""

  sample_id: str
  action_model: str
  outcome: str
  passed: bool | None
  checks: dict
  seconds: float | None
  reason: str = ""


@dataclasses.dataclass
class Counts:
  """Scored and passed cases, and for each check (passed, applicable).

  `passed` and a check are None when the number is not known.
  """

  scored: int = 0
  passed: int | None = 0
  checks: dict = dataclasses.field(
      default_factory=lambda: {name: (0, 0) for name in CHECKS}
  )

  def add(self, case: FinishedCase) -> None:
    """Counts one scored case."""
    self.scored += 1
    self.passed += bool(case.passed)
    for name in CHECKS:
      verdict = case.checks.get(name)
      if isinstance(verdict, bool):
        passed, applicable = self.checks[name]
        self.checks[name] = (passed + verdict, applicable + 1)


@dataclasses.dataclass
class Notice:
  """A message of the runner that the user has to see."""

  level: str
  text: str


class Run:
  """One runner process of the call: a task setting, or the --input dataset.

  The status is "pending" until the run starts and "running" until its
  process ends. Then it is "complete" (every case scored), "incomplete" (the
  runner accounted for cases that are not scored), "failed" (the runner ended
  with an error of another kind), "interrupted", or "not_started".

  With --max_retries an incomplete run is started again. `retry` is the
  number of that start, 0 for the first one, and the other fields are those
  of the newest start only.
  """

  def __init__(self, setting: str | None, name: str | None):
    self.setting = setting
    self.name = name
    self.retry = 0
    self.max_retries = 0
    self.status = "pending"
    self.started_at: float | None = None
    self.ended_at: float | None = None
    self.return_code: int | None = None
    self.scheduled: int | None = None
    self.reused = 0
    self.workers: int | None = None
    self.running: dict[tuple[str, str], RunningCase] = {}
    self.recent: collections.deque[FinishedCase] = collections.deque(
        maxlen=RECENT_CASES
    )
    self.finished = 0
    self.skipped: collections.Counter[str] = collections.Counter()
    self.failed = 0
    self.live: dict[str, Counts] = {}
    self.notices: list[Notice] = []
    self.totals: dict | None = None
    self.summary: dict[str, Counts] | None = None
    self.log_tail: list[str] = []

  @property
  def label(self) -> str:
    """How the run is named in a table: its setting, or its run name."""
    return self.setting or self.name or "run"

  @property
  def ended(self) -> bool:
    """Whether the runner process of this run has ended."""
    return self.status not in ("pending", "running", "not_started")

  @property
  def endpoint_unreachable(self) -> bool:
    """Whether the run ended because the model endpoint stopped answering."""
    return self.return_code == _ENDPOINT_UNREACHABLE_EXIT_CODE

  def live_counts(self) -> Counts:
    """Counts of the cases scored in this call."""
    total = Counts()
    for counts in self.live.values():
      total.scored += counts.scored
      total.passed += counts.passed
      for name in CHECKS:
        total.checks[name] = tuple(
            a + b for a, b in zip(total.checks[name], counts.checks[name])
        )
    return total

  def counts(self) -> Counts | None:
    """Counts of the whole run.

    A complete run has the counts of its end-of-run summary. A run without a
    summary has the counts of this call when they cover every scored case of
    the run; with cases of earlier runs the pass counts are not known. None
    is returned when nothing is known about the run.
    """
    if self.summary is not None:
      total = Counts()
      for counts in self.summary.values():
        total.scored += counts.scored
        total.passed += counts.passed
        for name in CHECKS:
          if counts.checks.get(name) is not None:
            total.checks[name] = tuple(
                a + b for a, b in zip(total.checks[name], counts.checks[name])
            )
      return total
    live = self.live_counts()
    if self.totals is None:
      return live if self.scheduled is not None else None
    if live.scored == self.totals["scored"]:
      return live
    return Counts(
        scored=self.totals["scored"],
        passed=None,
        checks=dict.fromkeys(CHECKS),
    )

  def unscored(self) -> dict[str, int]:
    """Cases of the run without a score, by kind, as the runner counted."""
    if self.totals is None:
      return {}
    return {
        kind: self.totals[kind]
        for kind in ("skipped", "failed", "not_started")
        if self.totals[kind]
    }

  @property
  def retry_evaluates_cases(self) -> bool:
    """Whether starting the run again has cases to evaluate.

    It has when the run ended with cases that are not scored and its runner
    scheduled cases this time. A runner that scheduled none found only cases
    it does not evaluate again, and would find the same ones the next time.
    """
    return self.status == "incomplete" and bool(self.scheduled)

  def seconds_left(self, now: float) -> float | None:
    """An estimate of the time until the scheduled cases are finished."""
    if not self.finished or not self.scheduled or self.started_at is None:
      return None
    remaining = max(0, self.scheduled - self.finished)
    return (now - self.started_at) / self.finished * remaining


class EvaluationProgress:
  """The state of one `multiverse eval` call, built from progress events.

  The object holds no lock and draws nothing. Times are passed in, so a
  scripted sequence of events gives the same state every time.
  """

  def __init__(self, runs, now: float, max_retries: int = 0):
    """Creates the state before the images are built.

    Args:
      runs: The (task setting, run name) of each run of the call, in order. A
        run of an --input dataset has no setting, and a run without
        --eval_name has no name until its runner reports one.
      now: The current time, in seconds of a monotonic clock.
      max_retries: The --max_retries of the call.
    """
    self.runs = [Run(setting, name) for setting, name in runs]
    self.max_retries = max_retries
    self.phase = "images"
    self.phase_started_at = now
    self.current: Run | None = None
    self.stopping = False

  def images_built(self, now: float) -> None:
    """Moves on from the image builds to the host dependency check."""
    self.phase = "host"
    self.phase_started_at = now

  def start_run(self, position: int, now: float) -> None:
    """Starts the run at the one-based `position`.

    A run that has ended is started again, as a retry: what its runner
    reported before is dropped, and its name is kept.
    """
    run = self.runs[position - 1]
    if run.ended:
      retry = run.retry + 1
      run = self.runs[position - 1] = Run(run.setting, run.name)
      run.retry = retry
    run.max_retries = self.max_retries
    self.phase = "runs"
    self.current = run
    run.status = "running"
    run.started_at = now

  def apply(self, event: dict, now: float) -> None:
    """Applies one event line of the current run; unknown lines are ignored."""
    run = self.current
    if run is None or not isinstance(event, dict):
      return
    if event.get("v") != EVENT_VERSION:
      return
    name = event.get("event")
    handler = _HANDLERS.get(name) if isinstance(name, str) else None
    if handler is not None:
      handler(run, event, now)

  def stop_requested(self) -> None:
    """Records that a signal asked the call to stop."""
    self.stopping = True

  def finish_run(
      self,
      return_code: int,
      interrupted: bool,
      now: float,
      log_tail=(),
  ) -> None:
    """Ends the current run with the exit status of its runner process.

    Args:
      return_code: Exit status of the runner.
      interrupted: Whether a signal ended the run.
      now: The current time.
      log_tail: The last lines of the runner's output. They are kept for a
        run that failed for a reason other than cases without a score.
    """
    run = self.current
    if run is None:
      return
    run.ended_at = now
    run.return_code = return_code
    run.running.clear()
    if interrupted:
      run.status = "interrupted"
    elif return_code == 0:
      run.status = "complete"
    elif run.unscored():
      run.status = "incomplete"
    else:
      run.status = "failed"
      run.log_tail = list(log_tail)
    self.current = None

  def finish(self) -> None:
    """Ends the call: a run that never started stays not started."""
    self.phase = "done"
    if self.current is not None:
      # The call ended while the runner was going, which only a signal does.
      self.current.status = "interrupted"
      self.current.running.clear()
      self.current = None
    for run in self.runs:
      if run.status == "pending":
        run.status = "not_started"

  @property
  def needs_resume(self) -> bool:
    """Whether running the same command again has cases left to evaluate."""
    return any(run.status != "complete" for run in self.runs)


def _text(event: dict, key: str) -> str:
  return str(event.get(key) or "")


def _number(event: dict, key: str) -> int:
  value = event.get(key)
  return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _on_run_started(run: Run, event: dict, now: float) -> None:
  del now
  run.name = _text(event, "eval_name") or run.name
  run.scheduled = _number(event, "scheduled")
  run.reused = _number(event, "reused")
  run.workers = _number(event, "workers")


def _on_case_started(run: Run, event: dict, now: float) -> None:
  identity = (_text(event, "sample_id"), _text(event, "action_model"))
  run.running[identity] = RunningCase(*identity, started_at=now)


def _on_case_scoring(run: Run, event: dict, now: float) -> None:
  del now
  case = run.running.get(
      (_text(event, "sample_id"), _text(event, "action_model"))
  )
  if case is not None:
    case.verifying = True


def _on_case_finished(run: Run, event: dict, now: float) -> None:
  identity = (_text(event, "sample_id"), _text(event, "action_model"))
  started = run.running.pop(identity, None)
  seconds = event.get("seconds")
  if not isinstance(seconds, (int, float)) or isinstance(seconds, bool):
    seconds = None if started is None else now - started.started_at
  checks = event.get("checks")
  passed = event.get("passed")
  case = FinishedCase(
      *identity,
      outcome=_text(event, "outcome"),
      passed=passed if isinstance(passed, bool) else None,
      checks=checks if isinstance(checks, dict) else {},
      seconds=seconds,
      reason=_text(event, "reason"),
  )
  run.finished += 1
  run.recent.append(case)
  if case.outcome == "scored":
    run.live.setdefault(case.action_model, Counts()).add(case)
  elif case.outcome == "skipped":
    run.skipped[case.action_model] += 1
  else:
    run.failed += 1


def _on_notice(run: Run, event: dict, now: float) -> None:
  del now
  text = _text(event, "text")
  if text:
    run.notices.append(Notice(_text(event, "level") or "warning", text))


def _on_run_finished(run: Run, event: dict, now: float) -> None:
  del now
  run.totals = {
      kind: _number(event, kind)
      for kind in ("declared", "scored", "skipped", "failed", "not_started")
  }
  models = event.get("models")
  if not isinstance(models, list):
    return
  run.summary = {}
  for model in models:
    if not isinstance(model, dict):
      continue
    checks = (
        model.get("checks") if isinstance(model.get("checks"), dict) else {}
    )
    run.summary[_text(model, "action_model")] = Counts(
        scored=_number(model, "scored"),
        passed=_number(model, "passed"),
        checks={
            name: (
                (
                    _number(checks[name], "passed"),
                    _number(checks[name], "total"),
                )
                if isinstance(checks.get(name), dict)
                else None
            )
            for name in CHECKS
        },
    )


_HANDLERS = {
    "run_started": _on_run_started,
    "case_started": _on_case_started,
    "case_scoring": _on_case_scoring,
    "case_finished": _on_case_finished,
    "notice": _on_notice,
    "run_finished": _on_run_finished,
}


class SubmissionProgress:
  """The state of one `multiverse submit` call, built from progress events.

  `multiverse.leaderboard.submit` reports what it is doing
  (`submission_activity`) and what it found: evaluations or a submission
  that cannot be submitted (`submission_refused`), a submission that passed
  its checks (`submission_checked`), and with --publish whether it was sent
  (`submission_publication`). Each of the three is kept as it was reported.
  """

  def __init__(self, now: float):
    """Creates the state of a call that started at `now`."""
    self.started_at = now
    self.activity: dict = {}
    self.refused: dict | None = None
    self.checked: dict | None = None
    self.publication: dict | None = None

  def apply(self, event: dict) -> None:
    """Applies one event line; unknown lines are ignored."""
    if not isinstance(event, dict) or event.get("v") != EVENT_VERSION:
      return
    name = event.get("event")
    if name == "submission_activity":
      self.activity = event
    elif name in (
        "submission_refused",
        "submission_checked",
        "submission_publication",
    ):
      setattr(self, name.removeprefix("submission_"), event)

  def tells_the_outcome(self, return_code: int) -> bool:
    """Whether the events account for the exit status of the command.

    They do not when the command ended on its own before it reported an
    outcome: a usage error, its --help, or an error of the program itself.
    """
    if self.refused is not None:
      return return_code == 1
    if self.checked is None:
      return False
    if not self.checked.get("publish"):
      return return_code == 0
    if self.publication is None:
      return False
    return return_code == (0 if self.publication.get("pull_request") else 1)
