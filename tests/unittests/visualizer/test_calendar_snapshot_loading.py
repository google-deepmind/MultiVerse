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

"""Exercise the debranded GUI bundle without importing simulator API packages."""

import asyncio
from collections import UserDict
import copy
from datetime import datetime
from datetime import timedelta
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest
from starlette.requests import Request


@pytest.fixture
def calendar_server(monkeypatch):
  flavor, service = "default", "gridwell_calendar"
  root = Path(__file__).resolve().parents[3]
  path = root / "visualizer" / "bundles" / flavor / "gui/backend/server.py"
  # The server adds its API directory to sys.path at import time.
  monkeypatch.setattr(sys, "path", sys.path.copy())
  spec = importlib.util.spec_from_file_location(
      f"calendar_snapshot_{flavor}", path
  )
  server = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(server)
  calendar = SimpleNamespace(DB={}, loads=[])

  def shift(state, hours):
    # Model Calendar's persisted-local versus runtime-UTC load/save contract.
    event = state["events"]["dinner"]
    event["start"] = (
        datetime.fromisoformat(event["start"]) + timedelta(hours=hours)
    ).isoformat()

  def load(state):
    calendar.loads.append(copy.deepcopy(state))
    calendar.DB.clear()
    calendar.DB.update(state)
    shift(calendar.DB, 6)

  calendar.load_state = load
  calendar.DB_MANAGER = SimpleNamespace(
      on_before_save=lambda state: shift(state, -6)
  )
  modules = {service: calendar}
  server.registry.services = {service: {}}
  monkeypatch.setattr(
      server,
      "importlib",
      SimpleNamespace(import_module=lambda name: modules[name.split(".")[0]]),
  )
  return server, service, calendar, modules


def state(*, runtime=False, title="Dinner"):
  return {
      "events": {
          "dinner": {
              "start": (
                  "2026-02-23T00:00:00" if runtime else "2026-02-22T18:00:00"
              ),
              "summary": title,
          }
      }
  }


def request_for(body=None, *, state_format=None, service=None):
  async def receive():
    return {"type": "http.request", "body": json.dumps(body).encode()}

  headers = []
  if state_format is not None:
    headers.append((b"x-multiverse-state-format", state_format.encode()))
  return Request(
      {
          "type": "http",
          "method": "POST",
          "path": "/",
          "headers": headers,
          "path_params": {"service_name": service} if service else {},
      },
      receive,
  )


@pytest.mark.parametrize(
    "state_format", [None, "persisted", "runtime-snapshot"]
)
def test_upload_and_reset_preserve_runtime_times(calendar_server, state_format):
  server, service, calendar, _ = calendar_server
  runtime = state_format == "runtime-snapshot"
  for title in ("Dinner", "Final dinner", "Dinner"):
    uploaded = state(runtime=runtime, title=title)
    response = asyncio.run(
        server.upload_databases(
            request_for(
                {service: uploaded},
                state_format=state_format,
            )
        )
    )
    assert response.status_code == 200
    expected = state(runtime=True, title=title)
    assert calendar.DB == expected
    assert server._preloaded_initial_state[service] == expected
    calendar.DB["events"]["dinner"]["summary"] = "Edited"
    response = asyncio.run(
        server.reset_service_state(request_for(service=service))
    )
    assert response.status_code == 200
    assert calendar.DB == expected
    assert uploaded == state(runtime=runtime, title=title)


def test_default_file_reset_uses_persisted_format(
    calendar_server, tmp_path, monkeypatch
):
  server, service, calendar, _ = calendar_server
  monkeypatch.setattr(server, "PROJECT_ROOT", tmp_path)
  db_dir = tmp_path / "DBs"
  db_dir.mkdir()
  (db_dir / f"{server._get_default_db_name(service)}.json").write_text(
      json.dumps(state())
  )
  response = asyncio.run(
      server.reset_service_state(request_for(service=service))
  )
  assert response.status_code == 200
  assert calendar.DB == state(runtime=True)


@pytest.mark.parametrize("runtime", [False, True])
def test_failed_upload_rolls_back_runtime_snapshots(calendar_server, runtime):
  server, service, calendar, modules = calendar_server
  calendar.DB.update(state(runtime=True))
  server._preloaded_initial_state[service] = copy.deepcopy(calendar.DB)
  other = SimpleNamespace(DB={"value": "old"})

  def load_other(new_state):
    other.DB.clear()
    other.DB.update(new_state)
    if new_state["value"] == "invalid":
      raise ValueError("Invalid fixture")

  other.load_state = load_other
  modules["other"] = other
  server.registry.services["other"] = {}
  response = asyncio.run(
      server.upload_databases(
          request_for(
              {
                  service: state(runtime=runtime, title="Changed"),
                  "other": {"value": "invalid"},
              },
              state_format="runtime-snapshot" if runtime else None,
          )
      )
  )
  assert response.status_code == 409
  assert json.loads(response.body)["loaded_apps"] == []
  assert calendar.DB == state(runtime=True)
  assert other.DB == {"value": "old"}
  assert server._preloaded_initial_state[service] == state(runtime=True)


def test_snapshot_copy_and_non_calendar_load_hooks(calendar_server):
  server, service, calendar, modules = calendar_server
  snapshot = state(runtime=True)
  server._load_service_state(service, calendar, snapshot, runtime_snapshot=True)
  assert snapshot == state(runtime=True)
  assert calendar.DB == snapshot
  assert calendar.loads == [state()]
  other = SimpleNamespace(DB=UserDict(), loads=[])

  def load_other(new_state):
    assert isinstance(new_state, dict)
    other.loads.append(copy.deepcopy(new_state))
    other.DB.clear()
    other.DB.update(new_state)

  other.load_state = load_other
  modules["other"] = other
  server.registry.services["other"] = {}
  response = asyncio.run(
      server.upload_databases(
          request_for(
              {"other": {"owner": "Uploaded"}},
              state_format="runtime-snapshot",
          )
      )
  )
  assert response.status_code == 200
  assert isinstance(server._preloaded_initial_state["other"], dict)
  other.DB["owner"] = "Edited"
  response = asyncio.run(
      server.reset_service_state(request_for(service="other"))
  )
  assert response.status_code == 200
  assert other.DB == {"owner": "Uploaded"}
  assert other.loads == [{"owner": "Uploaded"}, {"owner": "Uploaded"}]


def test_unknown_format_rejected_before_mutation(calendar_server):
  server, service, calendar, _ = calendar_server
  calendar.DB.update(state(runtime=True))
  response = asyncio.run(
      server.upload_databases(
          request_for(
              {service: state()},
              state_format="unknown",
          )
      )
  )
  assert response.status_code == 400
  assert calendar.DB == state(runtime=True)
  assert calendar.loads == []
