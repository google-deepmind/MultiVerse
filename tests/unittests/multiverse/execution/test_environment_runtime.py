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

"""Tests for multiverse.execution.environment_runtime."""

import os
import sys
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest

from multiverse.execution.environment_runtime import EnvironmentRuntime


def test_setup_file_system_uses_the_explicit_content_root():
  runtime = EnvironmentRuntime(root_folder="/content-root")

  with patch.object(sys, "path", []):
    runtime.setup_file_system([])
    assert sys.path == [
        "/content-root",
        "/content-root/APIs",
        "/content-root/Schemas",
        "/content-root/DBs",
        "/content-root/WS_DATA",
        "/content-root/workspace",
    ]


def test_setup_file_system_does_not_configure_a_tool_internal_model(
    monkeypatch,
):
  monkeypatch.delenv("DEFAULT_GEMINI_MODEL_NAME", raising=False)
  runtime = EnvironmentRuntime(root_folder="/content-root")

  with patch.object(sys, "path", []):
    runtime.setup_file_system([])

  assert "DEFAULT_GEMINI_MODEL_NAME" not in os.environ


def test_prepare_db_init_script_preserves_non_cursor_layout():
  runtime = EnvironmentRuntime()

  result = runtime.prepare_db_init_script(
      ["install", "initialize"], is_cursor_sample=False
  )

  assert result == "install\nimport os\ninitialize"
  assert (
      runtime.prepare_db_init_script(
          [None, "initialize"], is_cursor_sample=False
      )
      == "\nimport os\ninitialize"
  )


def test_prepare_db_init_script_does_not_inject_provider_credentials():
  runtime = EnvironmentRuntime()

  result = runtime.prepare_db_init_script(
      ["install", "initialize"], is_cursor_sample=True
  )

  assert "GOOGLE_API_KEY" not in result
  assert "GEMINI_API_KEY" not in result
  assert result.startswith("install\n")
  assert result.endswith("\ninitialize")


def test_prepare_db_init_script_adds_missing_json_import():
  runtime = EnvironmentRuntime()

  result = runtime.prepare_db_init_script(
      ["value = json.loads('{}')", ""],
      is_cursor_sample=False,
  )

  assert result.startswith("import json\n")


def test_initialize_database_wraps_the_execution_error():
  runtime = EnvironmentRuntime()

  with patch(
      "multiverse.execution.environment_runtime.execute_db_init",
      side_effect=RuntimeError("database exploded"),
  ):
    with pytest.raises(Exception, match="Error when initializing the DB"):
      runtime.initialize_database("code")


def test_initialize_database_never_installs_into_the_locked_env(monkeypatch):
  from multiverse.utils import notebook_utils

  invoked = []
  monkeypatch.setattr(
      notebook_utils.subprocess,
      "run",
      lambda *args, **kwargs: invoked.append((args, kwargs)),
  )
  runtime = EnvironmentRuntime()

  runtime.initialize_database(
      "!pip install uv\n"
      "!uv pip install -r /content/APIs/requirements.txt\n"
      "value = 1\n"
  )

  assert invoked == []


def test_initialize_database_fails_loudly_on_unexpected_install(monkeypatch):
  from multiverse.utils import notebook_utils

  monkeypatch.setattr(
      notebook_utils.subprocess, "run", lambda *args, **kwargs: None
  )
  runtime = EnvironmentRuntime()

  with pytest.raises(Exception, match="Error when initializing the DB"):
    runtime.initialize_database("!uv add requests\nvalue = 1\n")


def test_import_modules_populates_only_the_supplied_registry():
  registry = {}
  runtime = EnvironmentRuntime(module_registry=registry)
  imported = MagicMock(name="imported_module")

  with patch(
      "multiverse.execution.environment_runtime.importlib.import_module",
      return_value=imported,
  ) as import_module:
    runtime.import_modules(["slick"])

  import_module.assert_called_once_with("slick")
  assert registry == {"slick": imported}
