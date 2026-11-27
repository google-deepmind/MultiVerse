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

"""The visualizer shares the evaluation runtime's dependency-install policy."""

import json
from unittest.mock import Mock

import pytest

from visualizer.backend.multiverse import harness


def test_bundled_installs_are_skipped_but_setup_runs(tmp_path, monkeypatch):
  shell = Mock()
  monkeypatch.setattr(harness.subprocess, "run", shell)
  output = tmp_path / "setup-ran"
  sample = {
      "environment_config": {
          "initialization": {
              "install_dependencies_and_clone_repos_code": (
                  "!pip install uv\n!uv pip install -r"
                  " /content/APIs/requirements.txt"
              ),
              "setup_code": (
                  "from pathlib import"
                  f" Path\nPath({str(output)!r}).write_text('ready')"
              ),
          }
      }
  }
  harness.run_db_init(harness.extract_db_init_code(sample), str(tmp_path))
  shell.assert_not_called()
  assert output.read_text() == "ready"


@pytest.mark.parametrize(
    "command",
    [
        "pip install unexpected-package",
        "uv pip install pydantic==0.1",
        "python -m pip install unexpected-package",
        "uv add unexpected-package",
    ],
)
def test_unexpected_install_is_rejected_before_setup(
    tmp_path, monkeypatch, command
):
  shell = Mock()
  monkeypatch.setattr(harness.subprocess, "run", shell)
  output = tmp_path / "should-not-exist"
  with pytest.raises(RuntimeError, match="locked visualizer"):
    harness.run_db_init(
        f"!{command}\nfrom pathlib import Path\nPath({str(output)!r}).touch()",
        str(tmp_path),
    )
  shell.assert_not_called()
  assert not output.exists()


def test_non_install_shell_command_is_preserved(tmp_path, monkeypatch):
  shell = Mock()
  monkeypatch.setattr(harness.subprocess, "run", shell)
  harness.run_db_init(
      "!mkdir -p /tmp/example-task-directory\nvalue = 1", str(tmp_path)
  )
  shell.assert_called_once_with(
      "mkdir -p /tmp/example-task-directory",
      shell=True,
      check=True,
      capture_output=True,
  )


def test_default_database_uses_selected_runtime_and_preserves_fixture_text(
    tmp_path,
):
  fixture = json.dumps({"path": "/content/DBs/ContactsDefaultDB.json"})
  output = tmp_path / "observed.json"
  code = (
      "from pathlib import Path\nimport json\ndefault ="
      " json.loads(Path('/content/DBs/ContactsDefaultDB.json').read_text())\nfixture"
      f" = {fixture!r}\nother = '/content/notes.txt'\ntext = 'This text"
      " mentions"
      f" /content/DBs/ContactsDefaultDB.json.'\nPath({str(output)!r}).write_text(json.dumps([default,"
      " fixture, other, text]))"
  )
  for version in ("v1.0.0", "v1.1.0"):
    root = tmp_path / version
    (root / "APIs").mkdir(parents=True)
    (root / "DBs").mkdir()
    (root / "DBs" / "ContactsDefaultDB.json").write_text(
        json.dumps({"version": version})
    )
    harness.run_db_init(code, str(root / "APIs"))
    result = json.loads(output.read_text())
    assert result == [
        {"version": version},
        fixture,
        "/content/notes.txt",
        "This text mentions /content/DBs/ContactsDefaultDB.json.",
    ]


@pytest.mark.parametrize(
    "directory", ["APIs", "DBs", "Schemas", "WS_DATA", "workspace"]
)
def test_runtime_path_literals_match_only_whole_prefixes(tmp_path, directory):
  output = tmp_path / "path.txt"
  code = (
      "from pathlib import"
      f" Path\nPath({str(output)!r}).write_text('/content/{directory}/one.json'"
      f" + '\\n' + '/content/{directory}Suffix/file')"
  )
  harness.run_db_init(code, str(tmp_path / "APIs"))
  assert output.read_text().splitlines() == [
      str(tmp_path / directory / "one.json"),
      f"/content/{directory}Suffix/file",
  ]
