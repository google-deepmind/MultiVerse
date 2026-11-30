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

"""Tests for the one-run-per-eval lock."""

import os

import pytest

from multiverse import config as multiverse_config
from multiverse.benchmark import eval_lock
from multiverse.benchmark import runner as runner_mod


@pytest.fixture(autouse=True)
def _private_lock_dir(tmp_path, monkeypatch):
  lock_dir = tmp_path / "locks"
  lock_dir.mkdir()
  monkeypatch.setattr(eval_lock.tempfile, "gettempdir", lambda: str(lock_dir))


def test_second_run_of_the_same_eval_is_refused(tmp_path):
  eval_dir = str(tmp_path / "results" / "wave-ST-hermes")
  first = eval_lock.acquire_eval_run_lock(eval_dir)
  try:
    with pytest.raises(eval_lock.EvalAlreadyRunningError) as raised:
      eval_lock.acquire_eval_run_lock(eval_dir)
    assert "wave-ST-hermes" in str(raised.value)
    assert "--eval_name" in str(raised.value)
  finally:
    eval_lock.release_eval_run_lock(first)


def test_lock_is_free_again_after_release(tmp_path):
  eval_dir = str(tmp_path / "results" / "wave-ST-hermes")
  eval_lock.release_eval_run_lock(eval_lock.acquire_eval_run_lock(eval_dir))

  again = eval_lock.acquire_eval_run_lock(eval_dir)

  eval_lock.release_eval_run_lock(again)


def test_different_evals_do_not_block_each_other(tmp_path):
  first = eval_lock.acquire_eval_run_lock(str(tmp_path / "wave-ST-hermes"))
  second = eval_lock.acquire_eval_run_lock(str(tmp_path / "wave-MT-hermes"))

  eval_lock.release_eval_run_lock(first)
  eval_lock.release_eval_run_lock(second)


def test_same_name_under_another_results_root_is_a_different_eval(tmp_path):
  first = eval_lock.acquire_eval_run_lock(str(tmp_path / "a" / "wave-ST"))
  second = eval_lock.acquire_eval_run_lock(str(tmp_path / "b" / "wave-ST"))

  eval_lock.release_eval_run_lock(first)
  eval_lock.release_eval_run_lock(second)


def test_the_same_setting_of_two_evaluations_does_not_share_a_lock(tmp_path):
  """A task setting is saved as `<eval_name>/<SETTING>`. The lock is that of
  the folder of the run, so it is not shared with the same setting of another
  evaluation, with another setting of the same one, or with a run in a folder
  of its own."""
  results = tmp_path / "results"
  runs = ("my-model/ST", "other-model/ST", "my-model/IF", "my-model-ST")
  paths = [eval_lock.eval_run_lock_path(str(results / run)) for run in runs]
  assert len(set(paths)) == len(runs)

  held = [eval_lock.acquire_eval_run_lock(str(results / run)) for run in runs]
  try:
    assert sorted(os.listdir(os.path.dirname(paths[0]))) == sorted(
        os.path.basename(path) for path in paths
    )
    # A second run of the same setting of the same evaluation is refused.
    with pytest.raises(eval_lock.EvalAlreadyRunningError) as raised:
      eval_lock.acquire_eval_run_lock(str(results / "my-model" / "ST"))
    assert "my-model/ST" in str(raised.value)
  finally:
    for lock_fd in held:
      eval_lock.release_eval_run_lock(lock_fd)


def test_runner_locks_the_folder_of_a_nested_run(tmp_path, monkeypatch):
  results = tmp_path / "results"
  monkeypatch.setattr(multiverse_config, "RESULTS_DIR", str(results))
  monkeypatch.setattr(runner_mod, "_EVAL_RUN_LOCK_FD", None)

  runner_mod._hold_eval_run_lock("my-model/ST")
  try:
    with pytest.raises(eval_lock.EvalAlreadyRunningError):
      eval_lock.acquire_eval_run_lock(str(results / "my-model" / "ST"))
    # The same setting of another evaluation, and the group's other settings,
    # are free.
    for free in ("other-model/ST", "my-model/IF", "my-model"):
      eval_lock.release_eval_run_lock(
          eval_lock.acquire_eval_run_lock(str(results / free))
      )
    # Taking the lock creates nothing under the results directory.
    assert not results.exists()
  finally:
    held, runner_mod._EVAL_RUN_LOCK_FD = runner_mod._EVAL_RUN_LOCK_FD, None
    eval_lock.release_eval_run_lock(held)


def test_symlinked_eval_dir_shares_the_lock_of_its_target(tmp_path):
  real = tmp_path / "real"
  real.mkdir()
  link = tmp_path / "link"
  os.symlink(real, link)
  first = eval_lock.acquire_eval_run_lock(str(real))
  try:
    with pytest.raises(eval_lock.EvalAlreadyRunningError):
      eval_lock.acquire_eval_run_lock(str(link))
  finally:
    eval_lock.release_eval_run_lock(first)


def test_release_accepts_no_lock():
  eval_lock.release_eval_run_lock(None)


def test_runner_exits_cleanly_when_the_eval_is_already_running(
    tmp_path, monkeypatch
):
  """The runner turns the refusal into a plain exit before doing any work."""
  results = tmp_path / "results"
  held = eval_lock.acquire_eval_run_lock(str(results / "wave-ST-hermes"))
  try:
    monkeypatch.setattr(multiverse_config, "RESULTS_DIR", str(results))
    monkeypatch.setattr(runner_mod, "_EVAL_RUN_LOCK_FD", None)

    with pytest.raises(SystemExit) as raised:
      runner_mod._hold_eval_run_lock("wave-ST-hermes")

    assert "already running" in str(raised.value)
    assert runner_mod._EVAL_RUN_LOCK_FD is None
  finally:
    eval_lock.release_eval_run_lock(held)


def test_runner_keeps_its_lock_until_main_releases_it(tmp_path, monkeypatch):
  results = tmp_path / "results"
  monkeypatch.setattr(multiverse_config, "RESULTS_DIR", str(results))
  monkeypatch.setattr(runner_mod, "_EVAL_RUN_LOCK_FD", None)
  monkeypatch.setattr(runner_mod, "_main_impl", lambda args: None)

  runner_mod._hold_eval_run_lock("wave-ST-hermes")
  assert runner_mod._EVAL_RUN_LOCK_FD is not None
  with pytest.raises(eval_lock.EvalAlreadyRunningError):
    eval_lock.acquire_eval_run_lock(str(results / "wave-ST-hermes"))

  runner_mod.main(object())

  assert runner_mod._EVAL_RUN_LOCK_FD is None
  eval_lock.release_eval_run_lock(
      eval_lock.acquire_eval_run_lock(str(results / "wave-ST-hermes"))
  )


def test_release_removes_the_lock_file(tmp_path):
  eval_dir = str(tmp_path / "results" / "wave-ST-hermes")
  lock_fd = eval_lock.acquire_eval_run_lock(eval_dir)
  path = eval_lock.eval_run_lock_path(eval_dir)
  assert os.path.exists(path)

  eval_lock.release_eval_run_lock(lock_fd)

  assert not os.path.exists(path)


def test_acquire_retries_when_the_file_was_unlinked_before_it_locked(
    tmp_path, monkeypatch
):
  """A holder that just finished unlinked the file we had already opened."""
  eval_dir = str(tmp_path / "results" / "wave-ST-hermes")
  real_is_same_file = eval_lock._is_same_file
  calls = []

  def stale_once(path, lock_stat):
    calls.append(path)
    return False if len(calls) == 1 else real_is_same_file(path, lock_stat)

  monkeypatch.setattr(eval_lock, "_is_same_file", stale_once)

  lock_fd = eval_lock.acquire_eval_run_lock(eval_dir)
  try:
    assert len(calls) == 2
    with pytest.raises(eval_lock.EvalAlreadyRunningError):
      eval_lock.acquire_eval_run_lock(eval_dir)
  finally:
    eval_lock.release_eval_run_lock(lock_fd)


def test_another_process_holding_the_lock_blocks_us_until_it_exits(tmp_path):
  import subprocess
  import sys
  import textwrap

  eval_dir = str(tmp_path / "results" / "wave-ST-hermes")
  child_code = textwrap.dedent("""
      import sys
      from multiverse.benchmark import eval_lock
      eval_lock.tempfile.gettempdir = lambda: sys.argv[2]
      fd = eval_lock.acquire_eval_run_lock(sys.argv[1])
      print("held", flush=True)
      sys.stdin.read()
      """)
  lock_dir = os.path.dirname(eval_lock.eval_run_lock_path(eval_dir))
  # eval_lock.py lives at <repo>/multiverse/benchmark/eval_lock.py.
  repo_root = os.path.dirname(
      os.path.dirname(os.path.dirname(eval_lock.__file__))
  )
  child = subprocess.Popen(
      [sys.executable, "-c", child_code, eval_dir, lock_dir],
      stdin=subprocess.PIPE,
      stdout=subprocess.PIPE,
      text=True,
      env={**os.environ, "PYTHONPATH": repo_root},
  )
  try:
    assert child.stdout.readline().strip() == "held"
    with pytest.raises(eval_lock.EvalAlreadyRunningError):
      eval_lock.acquire_eval_run_lock(eval_dir)
  finally:
    child.stdin.close()
    child.wait(timeout=30)

  eval_lock.release_eval_run_lock(eval_lock.acquire_eval_run_lock(eval_dir))
