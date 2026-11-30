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

"""Calendar runtime snapshots must not be loaded twice as local timestamps.

Run with the API dependencies installed:
  python -m unittest discover -s visualizer/tests -p 'test_calendar_state_roundtrip.py'
"""

import copy
import importlib.util
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from starlette.requests import Request

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from multiverse_cli.runtime import resolve_api_source_root

from visualizer.backend import playgrounds

APIS = Path(
    os.environ.get(
        "MULTIVERSE_APIS_DIR",
        resolve_api_source_root(repository_root=ROOT),
    )
)
sys.path.insert(0, str(APIS))
from gridwell_calendar import get_event
from gridwell_calendar.SimulationEngine import db as calendar_db

spec = importlib.util.spec_from_file_location(
    "calendar_test_server",
    ROOT / "visualizer/bundles/default/gui/backend/server.py",
)
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)


def request_for(body=None, *, runtime=False, service=None):
  async def receive():
    return {"type": "http.request", "body": json.dumps(body).encode()}

  headers = (
      [(b"x-multiverse-state-format", b"runtime-snapshot")] if runtime else []
  )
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


def persisted_calendar():
  state = copy.deepcopy(calendar_db.DEFAULT_DB_STRUCTURE)
  calendar = {
      "id": "primary",
      "summary": "Calendar",
      "primary": True,
      "timeZone": "America/Chicago",
  }
  state["calendars"]["primary"] = copy.deepcopy(calendar)
  state["calendar_list"]["primary"] = copy.deepcopy(calendar)
  state["events"]["primary:dinner"] = {
      "id": "dinner",
      "summary": "Family Dinner",
      "start": {
          "dateTime": "2026-02-22T18:00:00",
          "offset": "-06:00",
          "timeZone": "America/Chicago",
      },
      "end": {
          "dateTime": "2026-02-22T20:00:00",
          "offset": "-06:00",
          "timeZone": "America/Chicago",
      },
      "updated": "2026-02-15T12:00:00Z",
  }
  return state


class CalendarStateRoundtripTests(unittest.IsolatedAsyncioTestCase):

  def setUp(self):
    self.original_db = copy.deepcopy(calendar_db.DB)
    self.original_registry = server.registry.services
    self.original_preloaded = server._preloaded_initial_state.copy()
    server.registry.services = {"gridwell_calendar": {}}
    server._preloaded_initial_state.clear()
    calendar_db.load_state(persisted_calendar())
    self.initial = copy.deepcopy(calendar_db.DB)

  def tearDown(self):
    calendar_db.DB.clear()
    calendar_db.DB.update(self.original_db)
    server.registry.services = self.original_registry
    server._preloaded_initial_state.clear()
    server._preloaded_initial_state.update(self.original_preloaded)

  def assert_dinner_time(self):
    self.assertEqual(
        calendar_db.DB["events"]["primary:dinner"]["start"]["dateTime"],
        "2026-02-23T00:00:00",
    )
    event = get_event(
        eventId="dinner", calendarId="primary", timeZone="America/Chicago"
    )
    self.assertEqual(event["start"]["dateTime"], "2026-02-22T18:00:00-06:00")
    self.assertEqual(event["end"]["dateTime"], "2026-02-22T20:00:00-06:00")

  async def test_repeated_initial_final_initial_preserves_api_and_raw_times(
      self,
  ):
    final = copy.deepcopy(self.initial)
    final["events"]["primary:dinner"]["summary"] = "Family Dinner (final)"
    for state in (self.initial, final, self.initial, final, self.initial):
      response = await server.upload_databases(
          request_for({"gridwell_calendar": state}, runtime=True)
      )
      self.assertEqual(response.status_code, 200)
      self.assertEqual(calendar_db.DB, state)
      self.assert_dinner_time()
    self.assertEqual(
        self.initial["events"]["primary:dinner"]["start"]["dateTime"],
        "2026-02-23T00:00:00",
        "Caller-owned snapshot was mutated",
    )

  async def test_persisted_upload_still_normalizes_once(self):
    persisted = persisted_calendar()
    original = copy.deepcopy(persisted)
    response = await server.upload_databases(
        request_for({"gridwell_calendar": persisted})
    )
    self.assertEqual(response.status_code, 200)
    self.assert_dinner_time()
    self.assertEqual(persisted, original)
    self.assertEqual(
        server._preloaded_initial_state["gridwell_calendar"], calendar_db.DB
    )

  async def test_reset_uses_runtime_snapshot_after_preload_or_upload(self):
    for uploaded in (False, True):
      with self.subTest(uploaded=uploaded):
        if uploaded:
          await server.upload_databases(
              request_for({"gridwell_calendar": persisted_calendar()})
          )
        else:
          server._preloaded_initial_state["gridwell_calendar"] = copy.deepcopy(
              self.initial
          )
        calendar_db.DB["events"]["primary:dinner"]["summary"] = "Edited"
        response = await server.reset_service_state(
            request_for(service="gridwell_calendar")
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(calendar_db.DB, self.initial)
        self.assert_dinner_time()

  async def test_failed_multiservice_upload_rolls_back_without_time_shift(self):
    other = SimpleNamespace(DB={"value": "old"})

    def load_other(state):
      if state.get("value") == "invalid":
        raise ValueError("invalid fixture")
      other.DB.clear()
      other.DB.update(state)

    other.load_state = load_other
    server.registry.services["other"] = {}
    final = copy.deepcopy(self.initial)
    final["events"]["primary:dinner"]["summary"] = "Changed"
    with patch.object(
        server.importlib,
        "import_module",
        side_effect=lambda name: calendar_db
        if name.startswith("gridwell_calendar.")
        else other,
    ):
      response = await server.upload_databases(
          request_for(
              {
                  "gridwell_calendar": final,
                  "other": {"value": "invalid"},
              },
              runtime=True,
          )
      )
    self.assertEqual(response.status_code, 409)
    self.assertEqual(calendar_db.DB, self.initial)
    self.assertEqual(other.DB, {"value": "old"})
    self.assert_dinner_time()

  def test_other_service_load_hooks_are_retained(self):
    other = SimpleNamespace(DB={})
    loaded = []

    def load_other(state):
      loaded.append(state)
      other.DB.update(state)

    other.load_state = load_other
    server._load_service_state(
        "other", other, {"owner": "new"}, runtime_snapshot=True
    )
    self.assertEqual(loaded, [{"owner": "new"}])

  def test_playground_switch_marks_runtime_snapshot(self):
    bundle = str(ROOT / "visualizer/bundles/default")
    instance = {
        "sample_id": "test",
        "sample_revision": "one",
        "environment": "default",
        "apis_dir": str(APIS.parent),
        "gui_bundle": bundle,
        "services": ["gridwell_calendar"],
        "port": 12345,
        "auth_token": "test-only",
    }
    with (
        patch.object(playgrounds, "_get", return_value=instance),
        patch.object(playgrounds.http.client, "HTTPConnection") as connection,
    ):
      response = connection.return_value.getresponse.return_value
      response.status = 200
      response.read.return_value = b'{"loaded_apps": ["gridwell_calendar"]}'
      playgrounds.push_state(
          "test",
          {"gridwell_calendar": self.initial},
          sample_id="test",
          variant="final",
          environment="default",
          sample_revision="one",
          apis_dir=str(APIS.parent),
          gui_bundle=bundle,
      )
      sent = connection.return_value.request.call_args.kwargs
      self.assertEqual(
          sent["headers"]["X-MultiVerse-State-Format"], "runtime-snapshot"
      )
      self.assertEqual(
          json.loads(sent["body"]), {"gridwell_calendar": self.initial}
      )

  async def test_messages_mapping_wrapper_upload_and_reset(self):
    from contacts import DB as contacts_db
    from messages.SimulationEngine import db as messages_db

    original_data = copy.deepcopy(messages_db.DB._data)
    original_loaded = messages_db.DB._loaded
    original_link = messages_db.DB.use_live_link
    original_contacts = copy.deepcopy(contacts_db)
    try:
      state = copy.deepcopy(messages_db._FALLBACK_DB)
      state["current_user"]["display_name"] = "Screenshot Owner"
      server.registry.services["messages"] = {}
      response = await server.upload_databases(
          request_for({"messages": state}, runtime=True)
      )
      self.assertEqual(response.status_code, 200)
      self.assertIsInstance(server._preloaded_initial_state["messages"], dict)
      self.assertTrue(
          messages_db.DB.use_live_link, "Messages load hook was skipped"
      )
      messages_db.DB["current_user"]["display_name"] = "Edited"
      response = await server.reset_service_state(
          request_for(service="messages")
      )
      self.assertEqual(response.status_code, 200)
      self.assertEqual(
          messages_db.DB["current_user"]["display_name"], "Screenshot Owner"
      )
    finally:
      messages_db.DB._data.clear()
      messages_db.DB._data.update(original_data)
      messages_db.DB._loaded = original_loaded
      messages_db.DB.use_live_link = original_link
      contacts_db.clear()
      contacts_db.update(original_contacts)


if __name__ == "__main__":
  unittest.main()
