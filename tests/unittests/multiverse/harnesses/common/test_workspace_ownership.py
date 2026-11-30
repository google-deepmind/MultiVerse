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

"""Crash recovery and containment tests for managed harness workspaces."""

from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from types import SimpleNamespace

import pytest

from multiverse.harnesses.common import workspace_ownership as ownership


@pytest.fixture
def managed_root(tmp_path, monkeypatch):
  root = tmp_path / "managed"
  monkeypatch.setenv(ownership.WORKSPACE_ROOT_ENV, str(root))
  return root


def test_create_failure_propagates_original_error_when_rollback_also_fails(
    managed_root, monkeypatch
):
  """A rollback failure must not hide the creation failure that caused it."""
  real_open = os.open

  def flaky_open(path, flags, *args, **kwargs):
    if isinstance(path, str) and path.startswith("opencode-harness-"):
      raise OSError("original: post-mkdir descriptor confirmation failed")
    return real_open(path, flags, *args, **kwargs)

  monkeypatch.setattr(os, "open", flaky_open)

  def flaky_cleanup(_root_fd, _record):
    raise RuntimeError("cleanup: rollback could not remove the workspace")

  monkeypatch.setattr(ownership, "_secure_remove_workspace", flaky_cleanup)

  with pytest.raises(OSError, match="original: post-mkdir") as raised:
    ownership.create_managed_workspace("opencode_workspace")

  assert isinstance(raised.value.__cause__, RuntimeError)
  assert "cleanup: rollback" in str(raised.value.__cause__)


def test_live_owner_is_preserved_and_normal_cleanup_retires_record(
    managed_root,
):
  workspace = Path(ownership.create_managed_workspace("opencode_workspace"))
  (workspace / "state.json").write_text("{}", encoding="utf-8")

  assert ownership.reconcile_managed_workspaces() == {
      "removed": 0,
      "preserved": 1,
  }
  assert workspace.is_dir()
  assert ownership.remove_managed_workspace(
      str(workspace), expected_kind="opencode_workspace"
  )
  assert not workspace.exists()
  assert sorted(path.name for path in managed_root.iterdir()) == [
      ".workspace-ownership.lock"
  ]


def test_real_crashed_process_workspaces_are_reclaimed(managed_root):
  script = """
import json
import os
from pathlib import Path
import signal
from multiverse.harnesses.common.workspace_ownership import create_managed_workspace

paths = []
for kind in (
    "runtime_sample",
    "opencode_workspace",
    "openhands_workspace",
    "openclaw_workspace",
    "openclaw_isolation",
    "hermes_profile",
):
  path = Path(create_managed_workspace(kind))
  (path / "nested").mkdir()
  (path / "nested" / "evidence").write_text(kind, encoding="utf-8")
  paths.append(str(path))
print(json.dumps(paths), flush=True)
signal.pause()
"""
  environment = os.environ.copy()
  environment[ownership.WORKSPACE_ROOT_ENV] = str(managed_root)
  for name in (
      "MULTIVERSE_RUN_PID",
      "MULTIVERSE_RUN_STARTTIME",
      "MULTIVERSE_RUN_NONCE",
      "MULTIVERSE_RUN_OWNER_VERSION",
  ):
    environment.pop(name, None)
  process = subprocess.Popen(
      [sys.executable, "-c", script],
      stdout=subprocess.PIPE,
      stderr=subprocess.PIPE,
      text=True,
      env=environment,
  )
  assert process.stdout is not None
  paths = [Path(value) for value in json.loads(process.stdout.readline())]
  assert all(path.is_dir() for path in paths)
  os.kill(process.pid, signal.SIGKILL)
  _stdout, stderr = process.communicate(timeout=10)
  assert process.returncode == -signal.SIGKILL, stderr

  assert ownership.reconcile_managed_workspaces() == {
      "removed": len(paths),
      "preserved": 0,
  }
  assert all(not path.exists() for path in paths)


def test_crash_after_mkdir_before_active_record_is_recovered(managed_root):
  script = """
import os
from multiverse.harnesses.common import workspace_ownership as ownership

real_write = ownership._write_record
calls = 0
def crash_on_active(root_fd, record):
  global calls
  calls += 1
  if calls == 2:
    os._exit(74)
  real_write(root_fd, record)
ownership._write_record = crash_on_active
ownership.create_managed_workspace("openclaw_isolation")
"""
  environment = os.environ.copy()
  environment[ownership.WORKSPACE_ROOT_ENV] = str(managed_root)
  completed = subprocess.run(
      [sys.executable, "-c", script], env=environment, check=False
  )
  assert completed.returncode == 74
  assert any(
      path.name.startswith("openclaw-isolation-")
      for path in managed_root.iterdir()
  )

  assert ownership.reconcile_managed_workspaces() == {
      "removed": 1,
      "preserved": 0,
  }


def test_pid_reuse_is_classified_by_starttime(managed_root, monkeypatch):
  workspace = ownership.create_managed_workspace("openhands_workspace")
  actual = ownership._process_identity(os.getpid())
  assert actual is not None
  monkeypatch.setattr(
      ownership,
      "_process_identity",
      lambda _pid: ("S", str(int(actual[1]) + 1)),
  )

  assert ownership.reconcile_managed_workspaces() == {
      "removed": 1,
      "preserved": 0,
  }
  assert not os.path.exists(workspace)


def test_worker_workspace_uses_live_exported_runner_owner(managed_root):
  identity = ownership._process_identity(os.getpid())
  assert identity is not None
  runner_nonce = "b" * 32
  environment = os.environ.copy()
  environment.update({
      ownership.WORKSPACE_ROOT_ENV: str(managed_root),
      "MULTIVERSE_RUN_PID": str(os.getpid()),
      "MULTIVERSE_RUN_STARTTIME": identity[1],
      "MULTIVERSE_RUN_NONCE": runner_nonce,
      "MULTIVERSE_RUN_OWNER_VERSION": "1",
  })
  script = """
from multiverse.harnesses.common.workspace_ownership import create_managed_workspace
print(create_managed_workspace("opencode_workspace"), flush=True)
"""
  completed = subprocess.run(
      [sys.executable, "-c", script],
      check=True,
      capture_output=True,
      text=True,
      env=environment,
  )
  workspace = completed.stdout.strip()

  # The allocating worker is gone, but its parent runner still owns both the
  # Docker container and directory.  Reconciliation must preserve the mount.
  assert ownership.reconcile_managed_workspaces() == {
      "removed": 0,
      "preserved": 1,
  }
  assert ownership.remove_managed_workspace(
      workspace, expected_kind="opencode_workspace"
  )


def test_unreadable_secret_owner_fails_closed(managed_root, monkeypatch):
  workspace = ownership.create_managed_workspace("openclaw_isolation")
  monkeypatch.setattr(ownership, "_process_identity", lambda _pid: ("?", ""))

  with pytest.raises(
      ownership.SecretWorkspaceCleanupError,
      match="cannot be safely classified",
  ):
    ownership.reconcile_managed_workspaces()
  assert os.path.isdir(workspace)


def test_recursive_cleanup_unlinks_symlink_without_following_it(managed_root):
  outside = managed_root.parent / "must-survive"
  outside.write_text("safe", encoding="utf-8")
  workspace = Path(ownership.create_managed_workspace("opencode_workspace"))
  os.symlink(outside, workspace / "model-created-link")

  assert ownership.remove_managed_workspace(
      str(workspace), expected_kind="opencode_workspace"
  )
  assert outside.read_text(encoding="utf-8") == "safe"


def test_replaced_workspace_identity_is_never_deleted(managed_root):
  workspace = Path(ownership.create_managed_workspace("opencode_workspace"))
  original = workspace.with_name(workspace.name + "-original")
  workspace.rename(original)
  workspace.mkdir()
  marker = workspace / "not-owned"
  marker.write_text("preserve", encoding="utf-8")

  with pytest.raises(
      ownership.WorkspaceOwnershipError, match="identity changed"
  ):
    ownership.remove_managed_workspace(
        str(workspace), expected_kind="opencode_workspace"
    )
  assert marker.read_text(encoding="utf-8") == "preserve"


def test_unrecorded_secret_directory_blocks_reconciliation(managed_root):
  managed_root.mkdir(mode=0o700)
  unowned = managed_root / ("openclaw-isolation-" + "a" * 32)
  unowned.mkdir()
  (unowned / "id_ed25519").write_text("private", encoding="utf-8")

  with pytest.raises(
      ownership.SecretWorkspaceCleanupError, match="unowned entry"
  ):
    ownership.reconcile_managed_workspaces()
  assert unowned.is_dir()


def test_wrong_kind_cannot_delete_a_valid_workspace(managed_root):
  workspace = ownership.create_managed_workspace("opencode_workspace")

  with pytest.raises(
      ownership.WorkspaceOwnershipError, match="does not match cleanup"
  ):
    ownership.remove_managed_workspace(
        workspace, expected_kind="openhands_workspace"
    )
  assert os.path.isdir(workspace)


def test_lifecycle_fails_closed_when_secret_cleanup_is_unproven(monkeypatch):
  from multiverse.exceptions import HarnessSecurityError
  from multiverse.harnesses.common import lifecycle

  def fake_run_docker(arguments, **_kwargs):
    if arguments[:2] == ["ps", "-a"]:
      return SimpleNamespace(returncode=0, stdout="")
    if arguments[:2] in (["network", "ls"], ["volume", "ls"]):
      return SimpleNamespace(returncode=0, stdout="")
    raise AssertionError(f"unexpected Docker command: {arguments}")

  monkeypatch.setattr(lifecycle, "run_docker", fake_run_docker)
  monkeypatch.setattr(
      lifecycle,
      "protected_pending_create_resources",
      lambda _directory: frozenset(),
  )

  def fail_secret_cleanup(**_kwargs):
    raise ownership.SecretWorkspaceCleanupError("keys remain")

  monkeypatch.setattr(
      lifecycle,
      "reconcile_managed_workspaces",
      fail_secret_cleanup,
  )

  with pytest.raises(HarnessSecurityError) as raised:
    lifecycle._cleanup_orphan_containers_locked()  # noqa: SLF001
  assert raised.value.code == "orphan_secret_workspace_cleanup_unproven"
