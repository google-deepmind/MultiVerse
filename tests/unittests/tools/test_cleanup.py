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

"""Exercise cleanup with fake commands; never touch real Docker resources."""

import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "tools" / "cleanup.sh"


@pytest.fixture
def cleanup(tmp_path):
  calls = tmp_path / "calls.jsonl"
  commands = tmp_path / "bin"
  commands.mkdir()
  stub = f"#!{sys.executable}\n" + textwrap.dedent("""\
      import json, os, sys
      from pathlib import Path

      name = Path(sys.argv[0]).name
      args = sys.argv[1:]
      with open(os.environ['CLEANUP_TEST_CALLS'], 'a') as stream:
          stream.write(json.dumps([name, *args]) + '\\n')
      if name != 'docker':
          sys.exit(99)
      labels = json.loads(os.environ['CLEANUP_TEST_LABELS'])
      if args == ['ps', '-aq', '--filter', 'label=multiverse-run-pid']:
          if os.environ['CLEANUP_TEST_LIST_FAILURE'] == '1':
              sys.exit(1)
          print('\\n'.join(labels))
      elif args[:2] == ['inspect', '--format']:
          value = labels[args[-1]]
          if value is None:
              sys.exit(1)
          print(value)
      elif args[:2] == ['rm', '-f']:
          sys.exit(int(os.environ['CLEANUP_TEST_REMOVE_FAILURE']))
      else:
          sys.exit('Unexpected Docker invocation: ' + repr(args))
      """)
  # Only fakes are on PATH, including traps for host process commands.
  for name in ("docker", "pgrep", "pkill", "kill", "killall", "xargs"):
    executable = commands / name
    executable.write_text(stub)
    executable.chmod(0o755)

  def run(*args, labels=None, listing_failure=False, removal_failure=False):
    completed = subprocess.run(
        ["/bin/bash", str(_SCRIPT), *args],
        env={
            **os.environ,
            "PATH": str(commands),
            "CLEANUP_TEST_CALLS": str(calls),
            "CLEANUP_TEST_LABELS": json.dumps(labels or {}),
            "CLEANUP_TEST_LIST_FAILURE": str(int(listing_failure)),
            "CLEANUP_TEST_REMOVE_FAILURE": str(int(removal_failure)),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    recorded = (
        [json.loads(line) for line in calls.read_text().splitlines()]
        if calls.exists()
        else []
    )
    assert all(call[0] == "docker" for call in recorded)
    return completed, [call[1:] for call in recorded]

  return run


@pytest.mark.parametrize(
    "args", [("--all",), ("unknown",), ("--help", "--all")]
)
def test_cleanup_rejects_arguments_without_touching_docker(cleanup, args):
  completed, calls = cleanup(*args)
  assert completed.returncode == 2
  assert "unsupported arguments" in completed.stderr
  assert calls == []


@pytest.mark.parametrize("flag", ["--help", "-h"])
def test_cleanup_help_has_no_side_effects(cleanup, flag):
  completed, calls = cleanup(flag)
  assert completed.returncode == 0
  assert "Usage:" in completed.stdout
  assert calls == []


def test_cleanup_only_removes_containers_with_absent_valid_owner(cleanup):
  completed, calls = cleanup(
      labels={
          "dead-run": "2147483648",  # Beyond Linux's maximum PID.
          "live-run": str(os.getpid()),
          "unlabeled": "",
          "missing-label": "<no value>",
          "invalid-owner": "not-a-pid",
          "zero-owner": "0",
          "negative-owner": "-1",
          "inspection-failed": None,
      }
  )
  assert completed.returncode == 0
  assert calls[0] == ["ps", "-aq", "--filter", "label=multiverse-run-pid"]
  assert [call for call in calls if call[0] == "rm"] == [
      ["rm", "-f", "dead-run"]
  ]
  assert "Skipping container inspection-failed" in completed.stderr


@pytest.mark.parametrize("labels", [{}, {"live-run": str(os.getpid())}])
def test_cleanup_with_no_dead_owners_does_not_remove_anything(cleanup, labels):
  completed, calls = cleanup(labels=labels)
  assert completed.returncode == 0
  assert not any(call[0] == "rm" for call in calls)


def test_cleanup_stops_if_container_listing_fails(cleanup):
  completed, calls = cleanup(listing_failure=True)
  assert completed.returncode != 0
  assert calls == [["ps", "-aq", "--filter", "label=multiverse-run-pid"]]


def test_cleanup_reports_removal_failure(cleanup):
  completed, calls = cleanup(
      labels={"dead-run": "2147483648"}, removal_failure=True
  )
  assert completed.returncode != 0
  assert calls[-1] == ["rm", "-f", "dead-run"]
