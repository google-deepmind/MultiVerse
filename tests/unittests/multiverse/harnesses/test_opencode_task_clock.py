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

"""The OpenCode prompt clock follows trusted task metadata, not host time."""

import json
from unittest.mock import Mock

import pytest

from multiverse.exceptions import SetupInfrastructureError
from multiverse.harnesses.opencode import backend


@pytest.mark.parametrize(
    ("timestamp", "expected"),
    [
        ("2026-03-19T13:32:00Z", "Thu Mar 19 2026"),
        ("2026-03-19T00:30:00+14:00", "Thu Mar 19 2026"),
        ("2026-03-19T23:30:00-12:00", "Thu Mar 19 2026"),
        ("2026-03-19T13:32:00", "Thu Mar 19 2026"),
        ("2024-02-29T12:00:00+00:00", "Thu Feb 29 2024"),
        ("2026-04-03T12:00:00+00:00", "Fri Apr 03 2026"),
        (None, ""),
    ],
)
def test_formats_task_local_day_without_timezone_conversion(
    timestamp, expected
):
  assert backend._opencode_task_date(timestamp) == expected


@pytest.mark.parametrize("timestamp", ["", "invalid", "2026-02-30T12:00:00Z"])
def test_invalid_direct_clock_fails_before_container_or_workspace_creation(
    tmp_path, monkeypatch, timestamp
):
  run = Mock()
  monkeypatch.setattr(backend.subprocess, "run", run)
  workspace = tmp_path / "workspace"

  with pytest.raises(SetupInfrastructureError, match="simulation datetime"):
    backend.setup_opencode_container(
        container_name="opencode-test",
        port=7102,
        mcp_url="http://localhost:7101/mcp",
        model="openai/gpt-5.4",
        workspace=str(workspace),
        simulation_local_datetime=timestamp,
    )

  assert not workspace.exists()
  run.assert_not_called()


@pytest.mark.parametrize(
    ("timestamp", "expected"),
    [("2026-03-19T00:30:00+14:00", "Thu Mar 19 2026"), (None, "")],
)
def test_docker_clock_overrides_stale_env_file_and_host_values(
    tmp_path, monkeypatch, timestamp, expected
):
  env_file = tmp_path / "provider.env"
  env_file.write_text("MULTIVERSE_OPENCODE_TASK_DATE=stale-file\n")
  monkeypatch.setenv("MULTIVERSE_OPENCODE_TASK_DATE", "stale-host")
  run = Mock()
  monkeypatch.setattr(backend.subprocess, "run", run)

  backend.setup_opencode_container(
      container_name="opencode-test",
      port=7102,
      mcp_url="http://localhost:7101/mcp",
      model="openai/gpt-5.4",
      workspace=str(tmp_path / "workspace"),
      env_file=str(env_file),
      provider_environment={},
      resolved_image_id="sha256:" + "a" * 64,
      simulation_local_datetime=timestamp,
      log_progress=False,
  )

  argv = run.call_args.args[0]
  clock_index = argv.index(f"MULTIVERSE_OPENCODE_TASK_DATE={expected}")
  assert argv[clock_index - 1] == "-e"
  assert clock_index > argv.index("--env-file")
  assert not any(arg.startswith("TZ=") for arg in argv)


@pytest.mark.parametrize(
    "context",
    [
        None,
        "",
        "2026-03-19T13:32:00Z",
        "/// CURRENT DATETIME ///\ninvalid",
        (
            "/// CURRENT DATETIME ///\n2026-03-19T13:32:00Z\n"
            "/// CURRENT DATETIME ///\n2026-04-01T12:00:00Z"
        ),
    ],
)
def test_supplied_sample_requires_one_valid_marked_clock_before_startup(
    tmp_path, monkeypatch, context
):
  sample_file = tmp_path / "sample.json"
  sample_file.write_text(
      json.dumps(
          {"user_simulation_metadata": {"global_context_variables": context}}
      )
  )
  allocate = Mock()
  setup = Mock()
  monkeypatch.setattr(backend, "create_managed_workspace", allocate)
  monkeypatch.setattr(backend, "setup_opencode_container", setup)

  with pytest.raises(SetupInfrastructureError, match="CURRENT DATETIME"):
    backend.start_opencode_backend(
        container_name="opencode-test",
        port=7102,
        mcp_port=7101,
        action_model="openai/gpt-5.4",
        sample_file_path=str(sample_file),
    )

  allocate.assert_not_called()
  setup.assert_not_called()


@pytest.mark.parametrize("sample_contents", ["{}", "{", "null"])
def test_malformed_sample_fails_as_setup_error(tmp_path, sample_contents):
  sample_file = tmp_path / "sample.json"
  sample_file.write_text(sample_contents)

  with pytest.raises(SetupInfrastructureError, match="CURRENT DATETIME"):
    backend.start_opencode_backend(
        container_name="opencode-test",
        port=7102,
        mcp_port=7101,
        action_model="openai/gpt-5.4",
        sample_file_path=str(sample_file),
    )


def test_start_forwards_only_explicit_task_timestamp(tmp_path, monkeypatch):
  sample_file = tmp_path / "sample.json"
  sample_file.write_text(
      json.dumps({
          "user_simulation_metadata": {
              "global_context_variables": (
                  "Unrelated date: 2020-01-01T00:00:00Z\n"
                  "/// CURRENT DATETIME ///\n2026-03-19T00:30:00+14:00"
              )
          }
      })
  )
  workspace = str(tmp_path / "workspace")
  monkeypatch.setattr(
      backend, "create_managed_workspace", Mock(return_value=workspace)
  )
  setup = Mock()
  monkeypatch.setattr(backend, "setup_opencode_container", setup)
  monkeypatch.setattr(backend, "_wait_for_server", lambda _port: True)
  monkeypatch.setattr(
      backend,
      "_verify_runtime_catalog_loaded",
      lambda _port, _workspace, _selected_model: None,
  )
  monkeypatch.setattr(backend, "_wait_for_mcp", lambda _port: True)

  assert (
      backend.start_opencode_backend(
          container_name="opencode-test",
          port=7102,
          mcp_port=7101,
          action_model="openai/gpt-5.4",
          sample_file_path=str(sample_file),
      )
      == workspace
  )
  assert setup.call_args.kwargs["simulation_local_datetime"] == (
      "2026-03-19T00:30:00+14:00"
  )
