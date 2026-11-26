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

"""Process-shared serialization for repository-owned Docker builds."""

from __future__ import annotations

import contextlib
import fcntl
import os
import stat
import tempfile


def docker_build_lock_path() -> str:
  """Return the lock path shared with the standalone MultiVerse CLI."""
  return os.path.join(
      tempfile.gettempdir(), f"multiverse-docker-build-{os.getuid()}.lock"
  )


@contextlib.contextmanager
def exclusive_docker_build_lock():
  """Allow only one repository Docker build per local user at a time."""
  flags = os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW
  lock_fd = os.open(docker_build_lock_path(), flags, 0o600)
  try:
    lock_stat = os.fstat(lock_fd)
    if not stat.S_ISREG(lock_stat.st_mode) or lock_stat.st_uid != os.getuid():
      raise RuntimeError("Docker build lock is not a safe user-owned file")
    os.fchmod(lock_fd, 0o600)
    fcntl.flock(lock_fd, fcntl.LOCK_EX)
    try:
      yield
    finally:
      fcntl.flock(lock_fd, fcntl.LOCK_UN)
  finally:
    os.close(lock_fd)
