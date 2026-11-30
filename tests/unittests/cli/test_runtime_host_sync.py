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

"""Tests for safe process-shared host dependency synchronization."""

import os
from pathlib import Path
import subprocess
import sys
import textwrap
import time

from multiverse_cli import runtime
import pytest


def _write_sync_inputs(root: Path) -> None:
  (root / "cli").mkdir()
  (root / "uv.lock").write_text("lock-v1", encoding="utf-8")
  (root / "pyproject.toml").write_text("root-v1", encoding="utf-8")
  (root / "cli" / "pyproject.toml").write_text("cli-v1", encoding="utf-8")
  (root / ".python-version").write_text("3.12\n", encoding="utf-8")


def _recording_sync(root: Path, commands: list[list[str]]):
  def run(command, *, cwd, check):
    assert cwd == root.resolve()
    assert check is True
    commands.append(command)
    if command == ["uv", "sync"]:
      (root / ".venv" / "bin").mkdir(parents=True, exist_ok=True)
      (root / ".venv" / "bin" / "python").touch()
      (root / ".venv" / "pyvenv.cfg").write_text(
          "version = 3.12.9\n",
          encoding="utf-8",
      )

  return run


def test_host_sync_runs_on_miss_then_skips_fresh_venv(tmp_path):
  _write_sync_inputs(tmp_path)
  commands = []
  run = _recording_sync(tmp_path, commands)

  assert runtime.sync_host_environment(tmp_path, run_command=run) is True
  assert commands == [
      ["uv", "sync"],
      ["uv", "pip", "install", "-e", "cli/"],
  ]

  commands.clear()
  assert runtime.sync_host_environment(tmp_path, run_command=run) is False
  assert commands == []


def test_host_sync_reruns_when_inputs_change_or_interpreter_disappears(
    tmp_path,
):
  _write_sync_inputs(tmp_path)
  commands = []
  run = _recording_sync(tmp_path, commands)
  runtime.sync_host_environment(tmp_path, run_command=run)

  commands.clear()
  (tmp_path / "uv.lock").write_text("lock-v2", encoding="utf-8")
  assert runtime.sync_host_environment(tmp_path, run_command=run) is True
  assert len(commands) == 2

  commands.clear()
  (tmp_path / ".venv" / "bin" / "python").unlink()
  assert runtime.sync_host_environment(tmp_path, run_command=run) is True
  assert len(commands) == 2


def test_host_sync_fingerprint_tracks_every_environment_input(tmp_path):
  _write_sync_inputs(tmp_path)
  commands = []
  run = _recording_sync(tmp_path, commands)
  runtime.sync_host_environment(tmp_path, run_command=run)

  tracked_paths = (
      tmp_path / "pyproject.toml",
      tmp_path / "cli" / "pyproject.toml",
      tmp_path / ".python-version",
      tmp_path / ".venv" / "pyvenv.cfg",
  )
  for index, path in enumerate(tracked_paths):
    commands.clear()
    path.write_text(f"changed-{index}\n", encoding="utf-8")
    assert runtime.sync_host_environment(tmp_path, run_command=run) is True
    assert len(commands) == 2


def test_failed_sync_does_not_publish_a_fresh_stamp(tmp_path):
  _write_sync_inputs(tmp_path)
  commands = []
  run = _recording_sync(tmp_path, commands)
  runtime.sync_host_environment(tmp_path, run_command=run)
  stamp_path = tmp_path / ".multiverse-venv-sync.stamp"
  previous_stamp = stamp_path.read_text(encoding="ascii")
  (tmp_path / "uv.lock").write_text("lock-v2", encoding="utf-8")

  def fail_editable_install(command, *, cwd, check):
    if command == ["uv", "pip", "install", "-e", "cli/"]:
      raise subprocess.CalledProcessError(1, command)
    _recording_sync(tmp_path, [])(command, cwd=cwd, check=check)

  with pytest.raises(subprocess.CalledProcessError):
    runtime.sync_host_environment(tmp_path, run_command=fail_editable_install)

  assert stamp_path.read_text(encoding="ascii") == previous_stamp


def test_host_sync_lock_serializes_two_real_processes(tmp_path):
  marker = tmp_path / "markers"
  start = tmp_path / "start"
  worker = textwrap.dedent("""
      import sys
      import time
      from pathlib import Path
      from multiverse_cli.runtime import _exclusive_host_sync_lock

      root = Path(sys.argv[1])
      label = sys.argv[2]
      marker = root / "markers"
      (root / f"ready-{label}").touch()
      while not (root / "start").exists():
        time.sleep(0.01)
      with _exclusive_host_sync_lock(root):
        with marker.open("a", encoding="utf-8") as output:
          output.write(f"{label}:enter\\n")
          output.flush()
        time.sleep(0.25)
        with marker.open("a", encoding="utf-8") as output:
          output.write(f"{label}:exit\\n")
          output.flush()
      """)
  processes = [
      subprocess.Popen([sys.executable, "-c", worker, str(tmp_path), label])
      for label in ("a", "b")
  ]
  try:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not all(
        (tmp_path / f"ready-{label}").exists() for label in ("a", "b")
    ):
      time.sleep(0.01)
    assert all((tmp_path / f"ready-{label}").exists() for label in ("a", "b"))
    start.touch()
    for process in processes:
      assert process.wait(timeout=5) == 0
  finally:
    for process in processes:
      if process.poll() is None:
        process.kill()
        process.wait(timeout=5)

  lines = marker.read_text(encoding="utf-8").splitlines()
  assert lines in (
      ["a:enter", "a:exit", "b:enter", "b:exit"],
      ["b:enter", "b:exit", "a:enter", "a:exit"],
  )
