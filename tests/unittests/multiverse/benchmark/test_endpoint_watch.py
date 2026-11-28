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

"""Tests of the early stop for a model endpoint that stopped answering."""

import json
import queue
import threading
import unittest

from multiverse_cli import runtime as cli_runtime

from multiverse.benchmark import endpoint_watch
from multiverse.benchmark.endpoint_watch import drain_unstarted_tasks
from multiverse.benchmark.endpoint_watch import endpoint_unreachable_message
from multiverse.benchmark.endpoint_watch import ModelEndpointWatch
from multiverse.exceptions import SetupInfrastructureError
from multiverse.exceptions import TransientInfrastructureError


def _skip(provider="vllm", disposition="transient_infra", **fields):
  """The error text of a case that ended as a typed skip."""
  record = {
      "disposition": disposition,
      "error_kind": "upstream_5xx",
      "http_status": 500,
      "phase": "model_call",
      "provider": provider,
      **fields,
  }
  return (
      "OUTPUT_DISPOSITION_JSON: "
      + json.dumps(record, sort_keys=True)
      + "\ndetail the watch must not read"
  )


def _endpoint_down():
  raise TransientInfrastructureError(
      error_kind="endpoint_unavailable",
      phase="vllm_local_preflight",
      detail="connection refused",
  )


class _Clock:
  """A monotonic clock that tests move by hand."""

  def __init__(self):
    self.now = 1000.0

  def __call__(self):
    return self.now


class _Check:
  """An endpoint check that counts its calls and can be made to fail."""

  def __init__(self, failure=None):
    self.calls = 0
    self.failure = failure

  def __call__(self):
    self.calls += 1
    if self.failure is not None:
      self.failure()
    return {"profile": "local"}


class ModelEndpointWatchTest(unittest.TestCase):

  def test_a_dead_endpoint_is_found_from_a_vllm_skip(self):
    check = _Check(failure=_endpoint_down)
    watch = ModelEndpointWatch(check)

    self.assertFalse(watch.unreachable)
    self.assertTrue(watch.case_shows_endpoint_gone(_skip()))

    self.assertTrue(watch.unreachable)
    self.assertEqual(
        watch.unreachable_detail, "vllm_local_preflight/endpoint_unavailable"
    )
    self.assertEqual(check.calls, 1)

  def test_the_error_kind_of_the_skip_does_not_matter(self):
    # A refused connection reaches the runner as an upstream 5xx, a slow
    # request as a timeout. Only the check tells them apart.
    for fields in (
        {"error_kind": "timeout", "http_status": 408},
        {"error_kind": "connection", "http_status": 503},
        {"error_kind": "upstream_5xx", "http_status": 500},
    ):
      with self.subTest(fields=fields):
        check = _Check(failure=_endpoint_down)
        watch = ModelEndpointWatch(check)
        self.assertTrue(watch.case_shows_endpoint_gone(_skip(**fields)))
        self.assertEqual(check.calls, 1)

  def test_an_answering_endpoint_lets_the_run_go_on(self):
    check = _Check()
    watch = ModelEndpointWatch(check)

    self.assertFalse(
        watch.case_shows_endpoint_gone(
            _skip(error_kind="timeout", http_status=408)
        )
    )

    self.assertFalse(watch.unreachable)
    self.assertEqual(check.calls, 1)

  def test_other_failures_do_not_trigger_a_check(self):
    check = _Check(failure=_endpoint_down)
    watch = ModelEndpointWatch(check)
    for error_message in (
        None,
        "",
        "Traceback (most recent call last): ...",
        "OUTPUT_DISPOSITION_JSON: not json",
        _skip(provider="google"),
        _skip(provider=None),
        _skip(disposition="setup_infra", error_kind="authentication"),
        'OUTPUT_UNRESOLVED_JSON: {"error_kind": "malformed"}',
    ):
      with self.subTest(error_message=error_message):
        self.assertFalse(watch.case_shows_endpoint_gone(error_message))
    self.assertEqual(check.calls, 0)
    self.assertFalse(watch.unreachable)

  def test_an_endpoint_that_just_answered_is_not_asked_again_at_once(self):
    clock = _Clock()
    check = _Check()
    watch = ModelEndpointWatch(check, clock=clock)

    self.assertFalse(watch.case_shows_endpoint_gone(_skip()))
    clock.now += 29.0
    self.assertFalse(watch.case_shows_endpoint_gone(_skip()))
    self.assertEqual(check.calls, 1)

    clock.now += 2.0
    check.failure = _endpoint_down
    self.assertTrue(watch.case_shows_endpoint_gone(_skip()))
    self.assertEqual(check.calls, 2)

  def test_a_found_loss_is_not_checked_again(self):
    check = _Check(failure=_endpoint_down)
    watch = ModelEndpointWatch(check)
    self.assertTrue(watch.case_shows_endpoint_gone(_skip()))

    check.failure = None
    self.assertTrue(watch.case_shows_endpoint_gone(_skip()))
    self.assertTrue(watch.case_shows_endpoint_gone("unrelated failure"))
    self.assertEqual(check.calls, 1)

  def test_an_endpoint_that_rejects_the_run_also_stops_it(self):
    def wrong_model():
      raise SetupInfrastructureError(
          error_kind="model_identity_mismatch",
          phase="vllm_local_preflight",
          detail="the configured model is not served",
      )

    watch = ModelEndpointWatch(_Check(failure=wrong_model))

    self.assertTrue(watch.case_shows_endpoint_gone(_skip()))
    self.assertEqual(
        watch.unreachable_detail,
        "vllm_local_preflight/model_identity_mismatch",
    )

  def test_a_check_that_breaks_says_nothing_about_the_endpoint(self):
    def broken():
      raise RuntimeError("the check itself failed")

    check = _Check(failure=broken)
    watch = ModelEndpointWatch(check)

    self.assertFalse(watch.case_shows_endpoint_gone(_skip()))
    self.assertFalse(watch.unreachable)
    # No answer was recorded, so the next failed case asks again.
    self.assertFalse(watch.case_shows_endpoint_gone(_skip()))
    self.assertEqual(check.calls, 2)


class StopRunTest(unittest.TestCase):
  """The decision is made by the worker that ran the failed case."""

  def test_a_dead_endpoint_removes_the_waiting_cases(self):
    watch = ModelEndpointWatch(_Check(failure=_endpoint_down))
    tasks = queue.Queue()
    for name in ("waiting-1", "waiting-2"):
      tasks.put(name)

    self.assertIsNone(watch.unstarted_cases())
    watch.stop_run_if_endpoint_gone(_skip(), tasks)

    self.assertTrue(tasks.empty())
    self.assertEqual(watch.unstarted_cases(), 2)

  def test_an_answering_endpoint_leaves_the_waiting_cases(self):
    watch = ModelEndpointWatch(_Check())
    tasks = queue.Queue()
    tasks.put("waiting")

    watch.stop_run_if_endpoint_gone(_skip(), tasks)
    watch.stop_run_if_endpoint_gone("unrelated failure", tasks)

    self.assertEqual(tasks.qsize(), 1)
    self.assertIsNone(watch.unstarted_cases())

  def test_cases_that_fail_together_start_no_further_case(self):
    # Two workers lose the endpoint in the same moment. Each asks before it
    # takes its next case, so neither starts one of the three that wait. With
    # the decision in the thread that collects the results, a worker took one
    # of them first (seen in a run against a server that was stopped).
    check = _Check(failure=_endpoint_down)
    watch = ModelEndpointWatch(check)
    tasks = queue.Queue()
    for name in ("fails-1", "fails-2", "waiting-1", "waiting-2", "waiting-3"):
      tasks.put(name)
    both_running = threading.Barrier(2)
    started = []

    def worker():
      while True:
        try:
          name = tasks.get(timeout=0.2)
        except queue.Empty:
          return
        started.append(name)
        if name.startswith("fails"):
          both_running.wait(timeout=5)
          watch.stop_run_if_endpoint_gone(_skip(), tasks)
        tasks.task_done()

    workers = [threading.Thread(target=worker, daemon=True) for _ in range(2)]
    for thread in workers:
      thread.start()
    for thread in workers:
      thread.join(timeout=10)

    self.assertEqual(sorted(started), ["fails-1", "fails-2"])
    self.assertEqual(watch.unstarted_cases(), 3)
    self.assertEqual(check.calls, 1)


class DrainUnstartedTasksTest(unittest.TestCase):

  def test_waiting_cases_are_removed_and_counted(self):
    tasks = queue.Queue()
    for name in ("a", "b", "c"):
      tasks.put(name)

    self.assertEqual(drain_unstarted_tasks(tasks), 3)

    self.assertTrue(tasks.empty())
    self.assertEqual(drain_unstarted_tasks(tasks), 0)

  def test_join_returns_once_running_cases_end(self):
    tasks = queue.Queue()
    for name in ("running", "waiting-1", "waiting-2"):
      tasks.put(name)
    running = tasks.get()

    self.assertEqual(drain_unstarted_tasks(tasks), 2)

    joined = threading.Thread(target=tasks.join, daemon=True)
    joined.start()
    joined.join(timeout=0.2)
    self.assertTrue(joined.is_alive(), "the running case is still open")
    self.assertEqual(running, "running")
    tasks.task_done()
    joined.join(timeout=5)
    self.assertFalse(joined.is_alive())

  def test_a_shutdown_marker_is_not_counted_as_a_case(self):
    tasks = queue.Queue()
    tasks.put("case")
    tasks.put(None)

    self.assertEqual(drain_unstarted_tasks(tasks), 1)
    self.assertTrue(tasks.empty())


class MessageAndExitStatusTest(unittest.TestCase):

  def test_the_message_says_what_happened_and_what_to_do(self):
    message = endpoint_unreachable_message(
        "vllm_local_preflight/endpoint_unavailable", 57
    )

    self.assertIn("vllm_local_preflight/endpoint_unavailable", message)
    self.assertIn("57 scheduled case(s) were not started", message)
    self.assertIn("Restart the model server", message)
    self.assertIn("run the same command again", message)

  def test_the_command_line_knows_the_same_exit_status(self):
    self.assertEqual(endpoint_watch.MODEL_ENDPOINT_UNREACHABLE_EXIT_CODE, 74)
    self.assertEqual(
        cli_runtime.MODEL_ENDPOINT_UNREACHABLE_EXIT_CODE,
        endpoint_watch.MODEL_ENDPOINT_UNREACHABLE_EXIT_CODE,
    )

  def test_the_exit_status_is_not_one_of_the_container(self):
    from multiverse.execution import worker as execution_worker

    taken = set(execution_worker._DISPOSITION_EXIT_CODES.values()) | {
        execution_worker._UNRESOLVED_EXECUTION_EXIT_CODE
    }
    self.assertNotIn(endpoint_watch.MODEL_ENDPOINT_UNREACHABLE_EXIT_CODE, taken)


if __name__ == "__main__":
  unittest.main()
