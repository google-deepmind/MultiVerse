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

"""Tests for multiverse.execution.assertion_recheck."""

import json
from types import SimpleNamespace
from unittest import mock

import pytest

from multiverse.execution import assertion_recheck
from multiverse.verification.result_preparation import prepare_inference_inputs


def _prepared(final_assertion: str, modules=None):
  return SimpleNamespace(
      final_assertion_cells=[final_assertion],
      global_context_variables=None,
      setup_cells=["", ""],
      is_cursor_sample=False,
      modules=modules or ["mail"],
  )


def _runtime_with_module(module):
  runtime = mock.Mock()

  def import_modules(_modules):
    assertion_recheck.loaded_connector_modules["mail"] = module

  runtime.import_modules.side_effect = import_modules
  runtime.prepare_db_init_script.return_value = ""
  return runtime


@pytest.mark.parametrize("has_summary", [True, False])
def test_recheck_runs_only_current_assertion_and_overwrites_old_verdict(
    tmp_path,
    has_summary,
):
  storage = {"stale": True}

  class Database:
    DB = storage

    @staticmethod
    def load_state(_state):
      raise AssertionError("recheck must not run connector load hooks")

  module = SimpleNamespace(
      SimulationEngine=SimpleNamespace(db=Database),
  )
  last_message = {"type": "ai", "data": {"content": "Finished"}}
  summary = {
      "final_assertion_passed": False,
      "final_assertion_errors": ["old false error"],
  }
  current_assertion = (
      "from multiverse.execution.connector_registry import "
      "loaded_connector_modules\n"
      "db = loaded_connector_modules['mail'].SimulationEngine.db.DB\n"
      "assert db == {'recorded': 7}"
  )
  sample_path = tmp_path / "sample.json"
  result_path = tmp_path / "copied-result.json"
  sample_path.write_text("{}", encoding="utf-8")
  result_path.write_text(
      json.dumps({
          "assertion_code": "raise RuntimeError('old assertion ran')",
          "final_assertion_verdict": False,
          "final_assertion_errors": ["old false error"],
          "assertion_failing_line": 99,
          "final_db_state": {"mail": {"recorded": 7}},
          "trajectory": (
              [last_message, summary] if has_summary else [last_message]
          ),
      }),
      encoding="utf-8",
  )

  runtime = _runtime_with_module(module)
  with (
      mock.patch.object(
          assertion_recheck,
          "prepare_task",
          return_value=_prepared(current_assertion),
      ),
      mock.patch.object(
          assertion_recheck, "EnvironmentRuntime", return_value=runtime
      ),
      mock.patch.object(
          assertion_recheck, "configure_simulation_local_datetime"
      ),
  ):
    assert assertion_recheck.recheck_assertion(
        str(sample_path), str(result_path)
    )

  updated = json.loads(result_path.read_text(encoding="utf-8"))
  assert updated["assertion_code"] == current_assertion
  assert updated["final_assertion_verdict"] is True
  assert updated["final_assertion_errors"] == []
  assert "assertion_failing_line" not in updated
  if has_summary:
    assert updated["trajectory"][-1]["final_assertion_passed"] is True
    assert updated["trajectory"][-1]["final_assertion_errors"] == []
  else:
    assert updated["trajectory"] == [last_message]
  assert storage == {"recorded": 7}

  prepare_inference_inputs(updated)
  assert updated["final_assertion_verdict"] is True
  assert updated["final_assertion_errors"] == []


def test_recheck_records_current_assertion_failure_as_a_verdict(tmp_path):
  storage = {}
  database = SimpleNamespace(DB=storage)
  module = SimpleNamespace(
      SimulationEngine=SimpleNamespace(db=database),
  )
  sample_path = tmp_path / "sample.json"
  result_path = tmp_path / "copied-result.json"
  sample_path.write_text("{}", encoding="utf-8")
  result_path.write_text(
      json.dumps({
          "assertion_code": "assert True",
          "final_assertion_verdict": True,
          "final_assertion_errors": [],
          "final_db_state": {"mail": {}},
          "trajectory": [
              {"final_assertion_passed": True, "final_assertion_errors": []}
          ],
      }),
      encoding="utf-8",
  )

  runtime = _runtime_with_module(module)
  with (
      mock.patch.object(
          assertion_recheck,
          "prepare_task",
          return_value=_prepared("assert False, 'current failure'"),
      ),
      mock.patch.object(
          assertion_recheck, "EnvironmentRuntime", return_value=runtime
      ),
      mock.patch.object(
          assertion_recheck, "configure_simulation_local_datetime"
      ),
  ):
    assert not assertion_recheck.recheck_assertion(
        str(sample_path), str(result_path)
    )

  updated = json.loads(result_path.read_text(encoding="utf-8"))
  assert updated["assertion_code"] == "assert False, 'current failure'"
  assert updated["final_assertion_verdict"] is False
  assert updated["final_assertion_errors"] == ["current failure"]
  assert updated["assertion_failing_line"] == 1
  assert updated["trajectory"][-1]["final_assertion_passed"] is False
  assert updated["trajectory"][-1]["final_assertion_errors"] == [
      "current failure"
  ]


def test_recheck_runs_current_initializer_before_restoring_recorded_state(
    tmp_path,
):
  calls = []

  class TrackingStorage(dict):

    def clear(self):
      calls.append("restore")
      assert module._CURRENT_INITIALIZER_SNAPSHOT == {"initial": True}
      super().clear()

  storage = TrackingStorage({"initial": True})

  class Database:
    DB = storage

    @staticmethod
    def load_state(_state):
      raise AssertionError("recheck must not run connector load hooks")

  module = SimpleNamespace(
      SimulationEngine=SimpleNamespace(db=Database),
  )
  runtime = mock.Mock()
  runtime.prepare_db_init_script.return_value = "current initializer"

  def initialize_database(code):
    calls.append("initializer")
    assert code == "current initializer"
    module._CURRENT_INITIALIZER_SNAPSHOT = dict(storage)

  def import_modules(_modules):
    calls.append("import")
    assert module._CURRENT_INITIALIZER_SNAPSHOT == {"initial": True}
    assertion_recheck.loaded_connector_modules["mail"] = module

  runtime.initialize_database.side_effect = initialize_database
  runtime.import_modules.side_effect = import_modules

  sample_path = tmp_path / "sample.json"
  result_path = tmp_path / "copied-result.json"
  sample_path.write_text("{}", encoding="utf-8")
  result_path.write_text(
      json.dumps({
          "assertion_code": "raise RuntimeError('old assertion ran')",
          "final_assertion_verdict": False,
          "final_assertion_errors": ["old false error"],
          "final_db_state": {"mail": {"recorded": 7}},
      }),
      encoding="utf-8",
  )
  last_message = {"type": "ai", "data": {"content": "Finished"}}
  summary = {
      "final_assertion_passed": False,
      "final_assertion_errors": ["old false error"],
  }
  current_assertion = (
      "from multiverse.execution.connector_registry import "
      "loaded_connector_modules\n"
      "module = loaded_connector_modules['mail']\n"
      "assert module._CURRENT_INITIALIZER_SNAPSHOT == {'initial': True}\n"
      "assert module.SimulationEngine.db.DB == {'recorded': 7}"
  )

  with (
      mock.patch.object(
          assertion_recheck,
          "prepare_task",
          return_value=_prepared(current_assertion),
      ),
      mock.patch.object(
          assertion_recheck, "EnvironmentRuntime", return_value=runtime
      ),
      mock.patch.object(
          assertion_recheck, "configure_simulation_local_datetime"
      ),
  ):
    assert assertion_recheck.recheck_assertion(
        str(sample_path), str(result_path)
    )

  assert calls == ["initializer", "import", "restore"]
  assert storage == {"recorded": 7}


def test_recheck_preserves_initializer_baseline_order_for_opt_in_connectors(
    tmp_path,
):
  calls = []
  storage = {}

  class Database:
    DB = storage

    @staticmethod
    def load_state(_state):
      raise AssertionError("recheck must not run connector load hooks")

  def capture_baseline():
    calls.append("capture")
    assert storage == {"phase": "initial"}
    module.baseline = dict(storage)

  module = SimpleNamespace(
      SimulationEngine=SimpleNamespace(db=Database),
      _MULTIVERSE_ASSERTION_RECHECK_CAPTURE_BASELINE=capture_baseline,
  )
  runtime = mock.Mock()
  runtime.prepare_db_init_script.return_value = "current initializer"

  def initialize_database(_code):
    calls.append("initializer")
    storage.clear()
    storage["phase"] = "fresh"

  def import_modules(_modules):
    calls.append("import")
    assertion_recheck.loaded_connector_modules["mail"] = module
    # A registry alias for the same connector must not run the hook twice.
    assertion_recheck.loaded_connector_modules["mail_alias"] = module

  runtime.initialize_database.side_effect = initialize_database
  runtime.import_modules.side_effect = import_modules

  sample_path = tmp_path / "sample.json"
  result_path = tmp_path / "copied-result.json"
  sample_path.write_text("{}", encoding="utf-8")
  result_path.write_text(
      json.dumps({
          "initial_db_state": {"mail": {"phase": "initial"}},
          "final_db_state": {"mail": {"phase": "final"}},
      }),
      encoding="utf-8",
  )
  last_message = {"type": "ai", "data": {"content": "Finished"}}
  summary = {
      "final_assertion_passed": False,
      "final_assertion_errors": ["old false error"],
  }
  current_assertion = (
      "from multiverse.execution.connector_registry import "
      "loaded_connector_modules\n"
      "module = loaded_connector_modules['mail']\n"
      "assert module.baseline == {'phase': 'initial'}\n"
      "assert module.SimulationEngine.db.DB == {'phase': 'final'}"
  )

  restore_db_state = assertion_recheck._restore_db_state

  def tracked_restore(modules, state, state_name):
    calls.append(f"restore:{state['mail']['phase']}")
    restore_db_state(modules, state, state_name)

  with (
      mock.patch.object(
          assertion_recheck,
          "prepare_task",
          return_value=_prepared(current_assertion),
      ),
      mock.patch.object(
          assertion_recheck, "EnvironmentRuntime", return_value=runtime
      ),
      mock.patch.object(
          assertion_recheck, "configure_simulation_local_datetime"
      ),
      mock.patch.object(
          assertion_recheck, "_restore_db_state", side_effect=tracked_restore
      ),
  ):
    assert assertion_recheck.recheck_assertion(
        str(sample_path), str(result_path)
    )

  assert calls == [
      "initializer",
      "import",
      "restore:initial",
      "capture",
      "restore:final",
  ]
  assert storage == {"phase": "final"}


def test_recheck_requires_recorded_initial_state_only_for_opt_in_hook(tmp_path):
  storage = {}

  class Database:
    DB = storage

    @staticmethod
    def load_state(state):
      storage.update(state)

  module = SimpleNamespace(
      SimulationEngine=SimpleNamespace(db=Database),
      _MULTIVERSE_ASSERTION_RECHECK_CAPTURE_BASELINE=lambda: None,
  )
  sample_path = tmp_path / "sample.json"
  result_path = tmp_path / "copied-result.json"
  sample_path.write_text("{}", encoding="utf-8")
  result_path.write_text(
      json.dumps({"final_db_state": {"mail": {"recorded": 7}}}),
      encoding="utf-8",
  )

  runtime = _runtime_with_module(module)
  with (
      mock.patch.object(
          assertion_recheck,
          "prepare_task",
          return_value=_prepared("assert True"),
      ),
      mock.patch.object(
          assertion_recheck, "EnvironmentRuntime", return_value=runtime
      ),
      mock.patch.object(
          assertion_recheck, "configure_simulation_local_datetime"
      ),
  ):
    try:
      assertion_recheck.recheck_assertion(str(sample_path), str(result_path))
    except RuntimeError as error:
      assert str(error) == "recorded result has no initial_db_state object"
    else:
      raise AssertionError("missing initial_db_state should fail for hook")


def test_restore_does_not_run_cross_service_load_hooks():
  contacts_storage = {}
  messages_storage = {}

  class ContactsDatabase:
    DB = contacts_storage

    @staticmethod
    def load_state(_state):
      raise AssertionError("recheck must not run connector load hooks")

  class MessagesDatabase:
    DB = messages_storage

    @staticmethod
    def load_state(_state):
      raise AssertionError("recheck must not run connector load hooks")

  modules = {
      "contacts": SimpleNamespace(
          SimulationEngine=SimpleNamespace(db=ContactsDatabase)
      ),
      "messages": SimpleNamespace(
          SimulationEngine=SimpleNamespace(db=MessagesDatabase)
      ),
  }
  final_state = {
      "contacts": {"myContacts": {"recorded": {"name": "Recorded"}}},
      "messages": {"recipients": {"backfill": {"name": "Backfill"}}},
  }

  with mock.patch.dict(
      assertion_recheck.loaded_connector_modules, modules, clear=True
  ):
    assertion_recheck._restore_final_db_state(
        ["contacts", "messages"], final_state
    )

  assert contacts_storage == final_state["contacts"]
  assert messages_storage == final_state["messages"]


def test_restore_keeps_recorded_calendar_timestamp_verbatim():
  storage = {}
  load_state_calls = []

  class CalendarDatabase:
    DB = storage

    @staticmethod
    def load_state(state):
      load_state_calls.append(state)
      storage.update(state)
      # Calendar's persisted-state loader converts local time to UTC. Running
      # that conversion on a recorded in-memory UTC value shifts it twice.
      storage["events"]["team:event"]["start"][
          "dateTime"
      ] = "2026-03-23T09:00:00"

  module = SimpleNamespace(
      SimulationEngine=SimpleNamespace(db=CalendarDatabase)
  )
  final_state = {
      "calendar": {
          "events": {
              "team:event": {
                  "start": {
                      "dateTime": "2026-03-23T10:00:00",
                      "offset": "+01:00",
                  }
              }
          }
      }
  }

  with mock.patch.dict(
      assertion_recheck.loaded_connector_modules,
      {"calendar": module},
      clear=True,
  ):
    assertion_recheck._restore_final_db_state(["calendar"], final_state)

  assert load_state_calls == []
  assert storage == final_state["calendar"]
  storage["events"]["team:event"]["start"]["dateTime"] = "changed"
  assert (
      final_state["calendar"]["events"]["team:event"]["start"]["dateTime"]
      == "2026-03-23T10:00:00"
  )


def test_main_treats_a_false_assertion_as_a_recorded_verdict(monkeypatch):
  monkeypatch.setattr(
      "sys.argv",
      [
          "assertion_recheck",
          "--sample",
          "/sample.json",
          "--result",
          "/result.json",
      ],
  )
  with mock.patch.object(
      assertion_recheck, "recheck_assertion", return_value=False
  ) as recheck:
    assertion_recheck.main()

  recheck.assert_called_once_with("/sample.json", "/result.json")
