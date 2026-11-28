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

"""Ends a run early when a self-hosted model endpoint stops answering."""

from __future__ import annotations

import queue
import threading
import time
from typing import Callable
from typing import Optional

from multiverse.benchmark import worker as _worker
from multiverse.exceptions import EvaluationDispositionError

# Exit status of the runner, and of `multiverse eval`, when a run was ended
# because the model endpoint stopped answering. It continues the series of the
# evaluation container (70 setup, 71 transient, 72 security, 73 unresolved).
# `multiverse_cli.runtime` holds the same number for the command line, which
# must not import this package.
MODEL_ENDPOINT_UNREACHABLE_EXIT_CODE = 74

# After the endpoint answered a check, later failures are not checked again
# for this long. A check can block for half a minute, and one slow request is
# not a reason to keep asking a healthy server.
_MIN_SECONDS_BETWEEN_CHECKS = 30.0


class ModelEndpointWatch:
  """Decides from failed cases whether the vLLM endpoint is gone.

  A case that ends as a transient infrastructure skip of the vLLM provider is
  the only trigger. The watch then repeats the endpoint check of the start of
  the run. A request that merely took too long leaves the endpoint answering,
  so the run goes on; a server that is down fails the check, and the run
  should start no further cases.

  The worker that ran the failed case asks, before it takes another case
  (`stop_run_if_endpoint_gone`). Asked later, from the thread that collects
  the results, the decision came after a free worker had already started one
  more case against the dead endpoint.
  """

  def __init__(
      self,
      check_endpoint: Callable[[], object],
      *,
      clock: Callable[[], float] = time.monotonic,
  ):
    """Creates a watch.

    Args:
      check_endpoint: Repeats the run-level endpoint check. It raises an
        `EvaluationDispositionError` when the endpoint cannot be used.
      clock: Monotonic time source, replaceable in tests.
    """
    self._check_endpoint = check_endpoint
    self._clock = clock
    self._last_answer_at: Optional[float] = None
    self._lock = threading.Lock()
    self._unstarted: Optional[int] = None
    self.unreachable_detail: Optional[str] = None

  @property
  def unreachable(self) -> bool:
    """Whether a check found the endpoint unusable."""
    return self.unreachable_detail is not None

  def stop_run_if_endpoint_gone(
      self, error_message: Optional[str], task_queue: queue.Queue
  ) -> None:
    """Removes the waiting cases when a failed case shows the endpoint gone.

    Workers whose cases end at the same moment wait for the one check.

    Args:
      error_message: The error text of the case that just failed.
      task_queue: The queue the workers take their cases from.
    """
    with self._lock:
      if self.case_shows_endpoint_gone(error_message):
        self._unstarted = (self._unstarted or 0) + drain_unstarted_tasks(
            task_queue
        )

  def unstarted_cases(self) -> Optional[int]:
    """The number of cases removed, or None while the run goes on."""
    with self._lock:
      return self._unstarted

  def case_shows_endpoint_gone(self, error_message: Optional[str]) -> bool:
    """Returns whether a failed case shows that the endpoint is gone.

    Args:
      error_message: The error text of a failed case, which starts with the
        disposition marker when the failure is a typed skip.
    """
    if self.unreachable:
      return True
    if not _is_vllm_transient_skip(error_message):
      return False
    now = self._clock()
    if (
        self._last_answer_at is not None
        and now - self._last_answer_at < _MIN_SECONDS_BETWEEN_CHECKS
    ):
      return False
    try:
      self._check_endpoint()
    except EvaluationDispositionError as error:
      self.unreachable_detail = (
          f"{getattr(error, 'phase', None) or 'endpoint_check'}/"
          f"{getattr(error, 'error_kind', None) or 'unknown'}"
      )
      return True
    except Exception:  # pylint: disable=broad-exception-caught
      # The check itself failed in an unexpected way. That says nothing about
      # the endpoint, so the run goes on and the next failed case asks again.
      return False
    self._last_answer_at = self._clock()
    return False


def _is_vllm_transient_skip(error_message: Optional[str]) -> bool:
  """Whether the error text is a transient infrastructure skip from vLLM."""
  record = _worker._parse_failure_disposition_marker(error_message or "")
  return (
      record is not None
      and record.get("disposition") == "transient_infra"
      and record.get("provider") == "vllm"
  )


def drain_unstarted_tasks(task_queue: queue.Queue) -> int:
  """Removes every case that no worker has taken yet and returns the count.

  Each removed case is acknowledged, so `task_queue.join()` returns once the
  cases already running have ended. A removed case leaves no result and no
  skip record: it was never attempted, and the next run of the same command
  evaluates it.
  """
  removed = 0
  while True:
    try:
      item = task_queue.get_nowait()
    except queue.Empty:
      return removed
    task_queue.task_done()
    if item is not None:
      removed += 1


def endpoint_unreachable_message(detail: str, unstarted: int) -> str:
  """Returns the message of a run that ended because the endpoint is gone."""
  return (
      "The model endpoint no longer passes the check made at the start of the"
      f" run ({detail}). {unstarted} scheduled case(s) were not started."
      " Restart the model server, confirm that its /v1/models address"
      " answers, then run the same command again: finished cases are kept and"
      " only the remaining ones are evaluated."
  )
