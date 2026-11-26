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

"""Tests for process-shared serialization of CLI Docker builds."""

import fcntl
import os
import subprocess

from multiverse_cli import runtime
import pytest


def test_build_lock_wraps_subprocess_and_iid_cleanup(monkeypatch):
  image_id = "sha256:" + "a" * 64
  events = []
  iid_path = None

  def record_flock(_fd, operation):
    nonlocal iid_path
    if operation == fcntl.LOCK_UN:
      assert iid_path is not None
      assert not os.path.exists(iid_path)
    events.append(("flock", operation))

  def run_docker(command, *, check):
    nonlocal iid_path
    assert check is True
    assert events == [("flock", fcntl.LOCK_EX)]
    events.append(("subprocess", command[0:2]))
    iid_path = command[command.index("--iidfile") + 1]
    with open(iid_path, "w", encoding="utf-8") as iid_file:
      iid_file.write(image_id + "\n")

  monkeypatch.setattr(runtime.fcntl, "flock", record_flock)
  monkeypatch.setattr(runtime.subprocess, "run", run_docker)

  assert runtime.build_docker_image(["-t", "test-image", "."]) == image_id
  assert events == [
      ("flock", fcntl.LOCK_EX),
      ("subprocess", ["docker", "build"]),
      ("flock", fcntl.LOCK_UN),
  ]


def test_build_lock_releases_when_docker_fails(monkeypatch):
  events = []

  def record_flock(_fd, operation):
    events.append(("flock", operation))

  def fail_docker(command, *, check):
    assert check is True
    events.append(("subprocess", command[0:2]))
    raise subprocess.CalledProcessError(1, command)

  monkeypatch.setattr(runtime.fcntl, "flock", record_flock)
  monkeypatch.setattr(runtime.subprocess, "run", fail_docker)

  with pytest.raises(subprocess.CalledProcessError):
    runtime.build_docker_image(["-t", "test-image", "."])

  assert events == [
      ("flock", fcntl.LOCK_EX),
      ("subprocess", ["docker", "build"]),
      ("flock", fcntl.LOCK_UN),
  ]
