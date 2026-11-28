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

"""Tests of the state that `multiverse eval` builds from progress events."""

from multiverse_cli.progress import CHECKS
from multiverse_cli.progress import EvaluationProgress
from multiverse_cli.progress import RECENT_CASES


def _event(name, **fields):
  return {"v": 1, "event": name, **fields}


def _started(progress, scheduled=4, reused=0, now=10.0):
  progress.start_run(1, now)
  progress.apply(
      _event(
          "run_started",
          eval_name="run-ST",
          action_models=["model"],
          scheduled=scheduled,
          reused=reused,
          workers=2,
      ),
      now,
  )
  return progress.runs[0]


def _finish_case(progress, sample_id, now, outcome="scored", **fields):
  checks = dict.fromkeys(CHECKS)
  checks.update(fields.pop("checks", {}))
  progress.apply(
      _event(
          "case_finished",
          sample_id=sample_id,
          action_model=fields.pop("action_model", "model"),
          outcome=outcome,
          checks=checks,
          **fields,
      ),
      now,
  )


def _progress(settings=("ST", "IF")):
  return EvaluationProgress(
      [(setting, f"run-{setting}") for setting in settings], 0.0
  )


def test_a_call_starts_with_the_image_build_and_pending_runs():
  progress = _progress()

  assert progress.phase == "images"
  assert [run.status for run in progress.runs] == ["pending", "pending"]
  progress.images_built(5.0)
  assert (progress.phase, progress.phase_started_at) == ("host", 5.0)
  # Events arrive from a runner; without one there is nothing to apply to.
  progress.apply(_event("case_started", sample_id="a", action_model="m"), 6.0)
  assert progress.runs[0].running == {}


def test_the_events_of_a_run_give_its_cases_and_counts():
  progress = _progress()
  run = _started(progress, scheduled=4, reused=3)

  progress.apply(
      _event("case_started", sample_id="a", action_model="model"), 11
  )
  progress.apply(
      _event("case_started", sample_id="b", action_model="model"), 12
  )
  progress.apply(
      _event("case_scoring", sample_id="a", action_model="model"), 20
  )

  assert (run.name, run.scheduled, run.reused, run.workers) == (
      "run-ST",
      4,
      3,
      2,
  )
  assert [
      (case.sample_id, case.verifying) for case in run.running.values()
  ] == [
      ("a", True),
      ("b", False),
  ]

  _finish_case(
      progress,
      "a",
      30,
      passed=True,
      seconds=18.5,
      checks={"final_assertion": True, "db_state": True, "rubric": True},
  )
  _finish_case(
      progress,
      "b",
      31,
      passed=False,
      checks={"final_assertion": True, "db_state": False},
  )
  _finish_case(progress, "c", 32, outcome="skipped", reason="rate_limit")
  _finish_case(progress, "d", 33, outcome="failed", reason="worker_failed")

  assert run.running == {}
  assert run.finished == 4
  assert (sum(run.skipped.values()), run.failed) == (1, 1)
  live = run.live_counts()
  assert (live.scored, live.passed) == (2, 1)
  assert live.checks == {
      "final_assertion": (2, 2),
      "db_state": (1, 2),
      "inspection": (0, 0),
      "rubric": (1, 1),
  }
  # The runner's time is shown when it reports one; otherwise the time
  # between the two events is.
  assert [case.seconds for case in run.recent] == [18.5, 19, None, None]
  assert run.recent[2].reason == "rate_limit"


def test_lines_of_another_version_or_kind_are_ignored():
  progress = _progress()
  run = _started(progress)

  progress.apply({"v": 2, "event": "case_started", "sample_id": "a"}, 11)
  progress.apply(_event("something_new", sample_id="a"), 11)
  progress.apply(_event(["not", "a", "name"]), 11)
  progress.apply("not an object", 11)
  progress.apply(_event("case_finished"), 11)
  progress.apply(_event("run_finished", models="not a list"), 11)

  assert run.running == {}
  # A line with missing fields still counts as a finished case without a
  # score, so a runner that reports less never stops the display.
  assert (run.finished, run.failed) == (1, 1)
  assert run.totals == dict.fromkeys(
      ("declared", "scored", "skipped", "failed", "not_started"), 0
  )
  assert run.summary is None


def test_only_the_last_cases_are_kept_for_the_table():
  progress = _progress()
  run = _started(progress, scheduled=20)

  for index in range(RECENT_CASES + 3):
    _finish_case(progress, f"case-{index}", 20 + index, passed=True)

  assert run.finished == RECENT_CASES + 3
  assert [case.sample_id for case in run.recent] == [
      f"case-{index}" for index in range(3, RECENT_CASES + 3)
  ]


def test_the_time_left_follows_the_cases_finished_so_far():
  progress = _progress()
  run = _started(progress, scheduled=10, now=100.0)

  assert run.seconds_left(160.0) is None
  _finish_case(progress, "a", 160.0, passed=True)
  _finish_case(progress, "b", 160.0, passed=True)

  # Two cases in a minute: eight more take four minutes.
  assert run.seconds_left(160.0) == 240.0


def _run_finished(progress, now=50, models=None, **totals):
  counts = {"declared": 4, "scored": 4, "skipped": 0, "failed": 0}
  counts["not_started"] = 0
  counts.update(totals)
  progress.apply(_event("run_finished", models=models, **counts), now)


def test_a_complete_run_has_the_counts_of_its_summary():
  progress = _progress()
  run = _started(progress, scheduled=1, reused=3)
  _finish_case(progress, "a", 20, passed=False)
  _run_finished(
      progress,
      models=[{
          "action_model": "model",
          "scored": 4,
          "passed": 3,
          "checks": {
              "final_assertion": {"passed": 4, "total": 4},
              "db_state": {"passed": 3, "total": 4},
              "inspection": None,
              "rubric": {"passed": 1, "total": 2},
          },
      }],
  )

  progress.finish_run(0, False, 60)

  assert run.status == "complete"
  assert progress.current is None
  counts = run.counts()
  assert (counts.scored, counts.passed) == (4, 3)
  assert counts.checks["db_state"] == (3, 4)
  assert counts.checks["inspection"] == (0, 0)
  assert run.counts("model").checks["inspection"] is None
  assert run.unscored() == {}
  # The second setting has not run, so the same command has work left.
  assert progress.needs_resume


def test_an_incomplete_run_of_this_call_alone_keeps_its_live_counts():
  progress = _progress()
  run = _started(progress, scheduled=3)
  _finish_case(progress, "a", 20, passed=True)
  _finish_case(progress, "b", 21, passed=False)
  _finish_case(progress, "c", 22, outcome="skipped")
  _run_finished(progress, declared=3, scored=2, skipped=1)

  progress.finish_run(1, False, 60, log_tail=["a line of output"])

  assert run.status == "incomplete"
  assert run.unscored() == {"skipped": 1}
  assert (run.counts().scored, run.counts().passed) == (2, 1)
  # The runner said why its exit status is not zero; its output is not shown.
  assert run.log_tail == []


def test_pass_counts_are_unknown_when_results_of_earlier_runs_are_reused():
  progress = _progress()
  run = _started(progress, scheduled=2, reused=8)
  _finish_case(progress, "a", 20, passed=True)
  _finish_case(progress, "b", 21, outcome="skipped")
  _run_finished(progress, declared=10, scored=9, skipped=1)

  progress.finish_run(1, False, 60)

  counts = run.counts()
  assert (counts.scored, counts.passed) == (9, None)
  assert counts.checks == dict.fromkeys(CHECKS)
  assert run.counts("model") is None


def test_a_runner_that_fails_for_another_reason_keeps_its_last_output():
  progress = _progress()
  run = _started(progress, scheduled=2)
  _finish_case(progress, "a", 20, passed=True)

  progress.finish_run(1, False, 60, log_tail=["Traceback", "ValueError: x"])

  assert run.status == "failed"
  assert run.log_tail == ["Traceback", "ValueError: x"]
  assert run.return_code == 1


def test_a_run_that_is_fully_scored_but_blocked_is_a_failure():
  progress = _progress()
  run = _started(progress, scheduled=2)
  _run_finished(progress, declared=2, scored=2)

  progress.finish_run(1, False, 60, log_tail=["aggregate is blocked"])

  assert run.status == "failed"
  assert run.log_tail == ["aggregate is blocked"]


def test_an_endpoint_that_is_gone_leaves_the_run_incomplete():
  progress = _progress()
  run = _started(progress, scheduled=5)
  progress.apply(
      _event("notice", level="warning", text="The model endpoint is gone."), 30
  )
  _run_finished(progress, declared=5, scored=1, skipped=1, not_started=3)

  progress.finish_run(74, False, 60)
  progress.finish()

  assert run.status == "incomplete"
  assert run.endpoint_unreachable
  assert [notice.text for notice in run.notices] == [
      "The model endpoint is gone."
  ]
  assert run.unscored() == {"skipped": 1, "not_started": 3}
  assert progress.runs[1].status == "not_started"
  assert progress.needs_resume


def test_an_interrupt_ends_the_run_and_leaves_the_rest_not_started():
  progress = _progress(("ST", "IF", "MT"))
  run = _started(progress, scheduled=5)
  progress.apply(_event("case_started", sample_id="a", action_model="m"), 20)
  progress.stop_requested()
  assert progress.stopping

  progress.finish_run(130, True, 60, log_tail=["Interrupt received"])
  progress.finish()

  assert run.status == "interrupted"
  assert run.running == {}
  assert run.log_tail == []
  assert [later.status for later in progress.runs[1:]] == [
      "not_started",
      "not_started",
  ]
  assert progress.phase == "done"


def test_a_call_that_ends_during_a_run_was_interrupted():
  progress = _progress()
  run = _started(progress)

  progress.finish()

  assert run.status == "interrupted"
  assert progress.current is None


def test_a_run_without_events_has_no_counts():
  progress = _progress()
  progress.start_run(1, 10.0)

  progress.finish_run(0, False, 20.0)

  run = progress.runs[0]
  assert run.status == "complete"
  assert run.counts() is None
  assert run.label == "ST"


def test_each_action_model_has_its_own_counts():
  progress = _progress()
  run = _started(progress, scheduled=4)
  _finish_case(progress, "a", 20, passed=True, action_model="first")
  _finish_case(progress, "a", 21, passed=False, action_model="second")
  _finish_case(progress, "b", 22, outcome="skipped", action_model="second")

  assert run.models() == ["model", "first", "second"]
  assert (run.counts("first").scored, run.counts("first").passed) == (1, 1)
  assert (run.counts("second").scored, run.counts("second").passed) == (1, 0)
  assert run.skipped["second"] == 1
  assert (run.counts().scored, run.counts().passed) == (2, 1)


def test_an_input_run_is_named_by_its_run_name():
  progress = EvaluationProgress([(None, None)], 0.0)
  progress.start_run(1, 1.0)
  run = progress.runs[0]

  assert run.label == "run"
  progress.apply(_event("run_started", eval_name="generated-name"), 2.0)
  assert run.label == "generated-name"
