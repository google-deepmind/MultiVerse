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

"""Refuse a second concurrent run of the same eval.

An eval directory has one outcome gate and one set of aggregate files, owned by
whichever invocation wrote the newest ``outcome_report``. Two invocations that
share an eval name (even with disjoint ``--action_models``) supersede each
other's gate and interleave logs, so the loser fails with "summary publication
gate was superseded" and its results are left unpublished. Hold an advisory
lock for the life of the process so the second invocation stops at the start
instead.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import stat
import tempfile

# Lock-file path for each descriptor this process currently holds.
_HELD_PATHS: dict[int, str] = {}


class EvalAlreadyRunningError(RuntimeError):
  """Another process already holds the run lock for this eval directory."""


def eval_run_lock_path(eval_dir: str) -> str:
  """Per-user lock path derived from the eval directory's real path."""
  digest = hashlib.sha256(
      os.path.realpath(eval_dir).encode("utf-8")
  ).hexdigest()[:16]
  return os.path.join(
      tempfile.gettempdir(), f"multiverse-eval-{os.getuid()}-{digest}.lock"
  )


def acquire_eval_run_lock(eval_dir: str) -> int:
  """Take the non-blocking exclusive lock and return its open descriptor.

  The caller keeps the descriptor open for as long as the run lasts; closing
  it (or exiting) releases the lock.
  """
  path = eval_run_lock_path(eval_dir)
  flags = os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW
  while True:
    lock_fd = os.open(path, flags, 0o600)
    try:
      lock_stat = os.fstat(lock_fd)
      if not stat.S_ISREG(lock_stat.st_mode) or lock_stat.st_uid != os.getuid():
        raise RuntimeError("Eval run lock is not a safe user-owned file")
      os.fchmod(lock_fd, 0o600)
      try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
      except BlockingIOError:
        raise EvalAlreadyRunningError(
            f"Another multiverse process is already running eval {eval_dir!r}"
            f" (lock {path}). Two concurrent runs of one eval share a single"
            " outcome gate and supersede each other. Wait for it to finish, or"
            " use a different --eval_name."
        ) from None
      # The previous holder unlinks the file when it finishes. If that
      # happened between our open and our flock we hold a dead inode that a
      # third process cannot see; start over on the live path.
      if not _is_same_file(path, lock_stat):
        os.close(lock_fd)
        continue
    except BaseException:
      os.close(lock_fd)
      raise
    _HELD_PATHS[lock_fd] = path
    return lock_fd


def _is_same_file(path: str, lock_stat: os.stat_result) -> bool:
  try:
    current = os.stat(path, follow_symlinks=False)
  except FileNotFoundError:
    return False
  return (current.st_dev, current.st_ino) == (
      lock_stat.st_dev,
      lock_stat.st_ino,
  )


def release_eval_run_lock(lock_fd: int | None) -> None:
  """Release a lock taken by :func:`acquire_eval_run_lock`.

  The lock file is removed while the lock is still held, so finished evals do
  not leave files behind in the temp directory.
  """
  if lock_fd is None:
    return
  path = _HELD_PATHS.pop(lock_fd, None)
  try:
    if path is not None and _is_same_file(path, os.fstat(lock_fd)):
      try:
        os.unlink(path)
      except FileNotFoundError:
        pass
    fcntl.flock(lock_fd, fcntl.LOCK_UN)
  finally:
    os.close(lock_fd)
