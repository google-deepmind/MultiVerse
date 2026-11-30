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

"""Worker checkpoints follow lifecycle cleanup and survive main-thread SIGINT."""

import multiprocessing
import os
from pathlib import Path
from queue import Queue
import signal
import sys
import threading
from types import SimpleNamespace
from unittest import mock

import pytest

from multiverse import config as multiverse_config
from multiverse.benchmark import runner
from multiverse.benchmark import worker
from multiverse.benchmark.scheduler import ScheduledTask
from multiverse.harnesses.hermes import backend as hermes_backend
from multiverse.results import publication
from multiverse.results.state import classify_result_state
from tests.unittests.multiverse.benchmark.test_secure_publication import _scored_result_bytes
from tests.unittests.multiverse.benchmark.test_secure_publication import _task


class _ObservedResults(Queue):

  def __init__(self, events):
    super().__init__()
    self.events = events

  def put(self, item, *args, **kwargs):
    self.events.append("queued")
    return super().put(item, *args, **kwargs)


@pytest.fixture
def worker_case(tmp_path, monkeypatch):
  events = []
  task = _task(tmp_path, _scored_result_bytes())
  task.pop("worker_status")
  spec = ScheduledTask(
      sample_file=task["sample_file"],
      sample_index=1,
      sample_id=task["sample_id"],
      agent="end_user_harness_agent",
      action_model="action",
      user_simulator_model="framework",
      image_name="unused-image",
      eval_name="eval",
      verifier_model="verifier",
      do_inference=True,
      source_result_path=None,
      publication=task["publication"],
      selection_ordinal=5,
      inference_identity=task["inference_identity"],
      scoring_identity=task["scoring_identity"],
  )
  case = SimpleNamespace(
      events=events,
      task=task,
      spec=spec,
      tasks=Queue(),
      results=_ObservedResults(events),
      shutdown=threading.Event(),
      logs=str(tmp_path / "published-logs"),
      credentials=SimpleNamespace(credential_values=()),
  )
  monkeypatch.setattr(multiverse_config, "OUTPUT_DIR", tmp_path / "output")
  monkeypatch.setattr(
      worker,
      "start_harness_containers",
      lambda *_args, **_kw: {"agent_port": 7102},
  )
  monkeypatch.setattr(
      worker, "build_harness_eval_runtime", lambda *_args, **_kw: ({}, [])
  )
  monkeypatch.setattr(
      worker,
      "run_docker_for_sample",
      lambda *_args, **_kw: (True, task["log_path"], None),
  )

  def score(*_args, **_kwargs):
    events.append("scored")
    return True, None, None

  def teardown(*_args, **_kwargs):
    # Prior units may already have progress queued, but this unit may not.
    assert case.results.qsize() == events.count("scored") - 1
    assert not Path(spec.publication.final_result_path).exists()
    events.append("teardown")

  def curate(**_kwargs):
    assert case.results.empty()
    assert not Path(spec.publication.final_result_path).exists()
    events.append("curator")
    return {}

  monkeypatch.setattr(worker, "_run_verifiers_on_host", score)
  monkeypatch.setattr(worker, "stop_harness_containers", teardown)
  monkeypatch.setattr(
      hermes_backend, "should_curate_after_sample", lambda *_args: True
  )
  monkeypatch.setattr(hermes_backend, "trigger_curator", curate)
  monkeypatch.setattr(worker.tqdm, "write", lambda *_args, **_kw: None)
  return case


def _checkpoint(case, result):
  case.events.append("checkpoint")
  runner._checkpoint_worker_result(
      result,
      {(case.spec.sample_id, case.spec.action_model): case.task},
      final_log_dir=case.logs,
      credential_snapshot=case.credentials,
  )


def _worker_kwargs(case, *, hermes=False, callback=None):
  return dict(
      harness_type="hermes" if hermes else "opencode",
      hermes_self_improving=hermes,
      hermes_curator_cadence_kind="per_n_samples" if hermes else "off",
      hermes_curator_cadence_interval=5 if hermes else None,
      shutdown_event=case.shutdown,
      credential_snapshot=case.credentials,
      on_task_completed=callback or (lambda result: _checkpoint(case, result)),
  )


def _run(case, **kwargs):
  case.tasks.put(case.spec)
  case.tasks.put(None)
  worker.run_task_worker(
      case.tasks,
      case.results,
      0,
      {"action": "model"},
      **_worker_kwargs(case, **kwargs),
  )


@pytest.mark.parametrize("hermes", [False, True])
def test_checkpoint_and_progress_wait_for_curator_and_teardown(
    worker_case, hermes
):
  case = worker_case
  _run(case, hermes=hermes)

  expected = ["scored"] + (["curator"] if hermes else [])
  assert case.events == expected + ["teardown", "checkpoint", "queued"]
  assert case.task["publication_status"] == "published"
  assert Path(case.spec.publication.final_result_path).is_file()
  assert case.results.get_nowait()[:3] == ("success", "sample", "action")
  assert case.tasks.unfinished_tasks == 0


@pytest.mark.parametrize("failure_point", ["curator", "teardown"])
def test_lifecycle_failure_blocks_real_checkpoint_publication(
    worker_case, monkeypatch, failure_point
):
  case = worker_case

  def fail(*_args, **_kwargs):
    assert case.results.empty()
    case.events.append(failure_point)
    raise RuntimeError(f"{failure_point} failed")

  if failure_point == "curator":
    monkeypatch.setattr(hermes_backend, "trigger_curator", fail)
  else:
    monkeypatch.setattr(worker, "stop_harness_containers", fail)

  _run(case, hermes=True)

  assert case.events == [
      "scored",
      "curator",
      "teardown",
      "checkpoint",
      "queued",
  ]
  assert case.task["publication_status"] == f"{failure_point}_failed"
  assert not Path(case.spec.publication.final_result_path).exists()
  assert case.tasks.unfinished_tasks == 0


def test_shutdown_before_required_curator_cannot_checkpoint_score(
    worker_case, monkeypatch
):
  case = worker_case

  def due(*_args):
    # Cancellation arrives after scoring, but before the required boundary.
    case.shutdown.set()
    return True

  trigger = mock.Mock()
  monkeypatch.setattr(hermes_backend, "should_curate_after_sample", due)
  monkeypatch.setattr(hermes_backend, "trigger_curator", trigger)
  _run(case, hermes=True)

  trigger.assert_not_called()
  assert case.events == ["scored", "teardown", "checkpoint", "queued"]
  assert case.task["publication_status"] == "curator_failed"
  assert not Path(case.spec.publication.final_result_path).exists()


def test_callback_exception_does_not_kill_worker_or_leave_queue_unfinished(
    worker_case,
):
  case = worker_case
  callbacks = []

  def failed_callback(result):
    callbacks.append(result)
    raise RuntimeError("checkpoint unavailable")

  # Two queued units exercise continuation after the first callback fails.
  case.tasks.put(case.spec)
  _run(case, callback=failed_callback)

  assert len(callbacks) == 2
  outcomes = [case.results.get_nowait(), case.results.get_nowait()]
  assert all(result[0] == "error" for result in outcomes)
  assert all(
      result[4].startswith("UNRESOLVED_PUBLICATION_FAILURE:")
      for result in outcomes
  )
  assert case.events == ["scored", "teardown", "queued"] * 2
  assert not (
      Path(case.spec.publication.stage_dir) / ".multiverse-teardown-failed"
  ).exists()
  assert case.tasks.unfinished_tasks == 0


def _sigint_checkpoint_child(case, committed, report):
  """Fork-only probe: SIGINT targets this process, never pytest's parent."""
  runner._install_latched_termination_handlers()
  original_link = os.link

  def pause_after_commit(source, target, **kwargs):
    original_link(source, target, **kwargs)
    if os.fspath(target) == os.fspath(case.spec.publication.final_result_path):
      committed.set()
      # Cleanup sets shutdown before joining this worker. Releasing here
      # forces it to wait for the checkpoint, not just the hard-link commit.
      if not case.shutdown.wait(timeout=10):
        raise RuntimeError("SIGINT cleanup did not release checkpoint")

  case.tasks.put(case.spec)
  case.tasks.put(None)
  thread = threading.Thread(
      target=worker.run_task_worker,
      args=(case.tasks, case.results, 0, {"action": "model"}),
      kwargs=_worker_kwargs(case),
      daemon=True,
  )
  try:
    with mock.patch.object(
        publication.os, "link", side_effect=pause_after_commit
    ):
      try:
        thread.start()
        threading.Event().wait(timeout=15)
        raise AssertionError("parent did not send SIGINT")
      except KeyboardInterrupt:
        assert (
            case.results.empty()
        ), "progress was delivered before checkpoint finished"
        failures = runner._cleanup_interrupted_worker_pool(
            [thread],
            case.shutdown,
            str(case.spec.publication.stage_dir),
            Queue(),
        )
    payload = runner.json.loads(
        Path(case.spec.publication.final_result_path).read_text()
    )
    report.send({
        "cleanup_failures": failures,
        "thread_alive": thread.is_alive(),
        "publication_status": case.task["publication_status"],
        "result_state": classify_result_state(payload),
        "progress_pending": case.results.qsize(),
        "stage_exists": Path(case.spec.publication.stage_dir).exists(),
        "exit_code": runner._termination_exit_code(),
    })
  except BaseException as error:
    report.send({"error": f"{type(error).__name__}: {error}"})
    raise
  finally:
    report.close()
  raise SystemExit(runner._termination_exit_code())


@pytest.mark.skipif(
    sys.platform != "linux", reason="uses Linux fork and SIGINT"
)
def test_real_sigint_during_worker_commit_preserves_score_before_progress_dequeue(
    worker_case,
):
  context = multiprocessing.get_context("fork")
  committed = context.Event()
  reader, writer = context.Pipe(duplex=False)
  process = context.Process(
      target=_sigint_checkpoint_child,
      args=(worker_case, committed, writer),
  )
  process.start()
  writer.close()
  try:
    assert committed.wait(
        timeout=10
    ), "worker did not reach the real hard-link commit"
    os.kill(process.pid, signal.SIGINT)
    assert reader.poll(15), "child did not finish cooperative cleanup"
    evidence = reader.recv()
    process.join(timeout=5)
    assert not process.is_alive()
    assert process.exitcode == 130
    assert evidence == {
        "cleanup_failures": [],
        "thread_alive": False,
        "publication_status": "published",
        "result_state": "scored",
        "progress_pending": 1,
        "stage_exists": False,
        "exit_code": 130,
    }
    assert Path(worker_case.spec.publication.final_result_path).is_file()
  finally:
    if process.is_alive():
      process.kill()
      process.join(timeout=5)
    reader.close()
