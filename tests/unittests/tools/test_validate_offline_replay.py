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

"""Regression coverage for the standalone, model-free replay adapter."""

import copy
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

from multiverse_cli.release import APPROVED_TOOL_VERSION
import pytest

SCRIPT = (
    Path(__file__).resolve().parents[3] / "tools" / "validate_offline_replay.py"
)
SPEC = importlib.util.spec_from_file_location("offline_replay", SCRIPT)
replay = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(replay)


def module(**tools):
  return SimpleNamespace(__all__=list(tools), **tools)


def call_steps(name, arguments=None):
  return [
      {"function_call": {"name": name, "arguments": arguments or {}}},
      {
          "function_call_response": {
              "name": name,
              "arguments": {"result": "recorded result"},
          }
      },
  ]


def code_steps(source):
  return [
      {"code": {"code": source, "code_output": "recorded output"}},
  ]


@pytest.mark.parametrize(
    "name",
    [
        "generic_reminders.create_reminder",
        "generic_reminders_create_reminder",
    ],
)
def test_structured_aliases_execute_the_same_declared_tool(name):
  observed = []

  def create_reminder(**kwargs):
    observed.append(kwargs)
    return {"id": "reminder_1", **kwargs}

  modules = {"generic_reminders": module(create_reminder=create_reminder)}
  gold_trajectory = {
      "steps": call_steps(name, {"repeat_every_n": 1.0, "title": "Check"})
  }
  original = copy.deepcopy(gold_trajectory)
  result = replay.replay_gold(gold_trajectory, modules)

  assert observed == [{"repeat_every_n": 1, "title": "Check"}]
  assert type(observed[0]["repeat_every_n"]) is int
  assert result["calls"][0]["result"]["id"] == "reminder_1"
  assert (
      result["gold_trajectory"]["steps"][1]["function_call_response"][
          "arguments"
      ]["result"]["id"]
      == "reminder_1"
  )
  assert result["gold_replay"]["executed_steps"] == 1
  assert result["gold_replay"]["status"] == "completed"
  assert gold_trajectory == original


def test_underscore_resolution_preserves_connector_and_method_underscores():
  modules = {
      "gridwell_calendar": module(get_event_by_id=lambda **kwargs: kwargs)
  }
  assert replay.resolve_call("gridwell_calendar_get_event_by_id", modules) == (
      "gridwell_calendar",
      "get_event_by_id",
  )


def test_ambiguous_flattened_alias_is_not_guessed():
  modules = {
      "foo": module(bar_baz=lambda: "first"),
      "foo_bar": module(baz=lambda: "second"),
  }
  with pytest.raises(ValueError, match="[Aa]mbiguous"):
    replay.resolve_call("foo_bar_baz", modules)
  assert replay.resolve_call("foo.bar_baz", modules) == ("foo", "bar_baz")


@pytest.mark.parametrize("name", ["other.read", "foo.missing", "foo.helper"])
def test_only_declared_public_tools_resolve(name):
  service = module(read=lambda: "visible")
  service.helper = lambda: "not a public tool"
  with pytest.raises(ValueError):
    replay.resolve_call(name, {"foo": service})


def test_code_expression_preserves_return_value_and_stdout():
  def read():
    print("fresh log")
    return {"value": 42}

  gold_trajectory = {"steps": code_steps("foo.read()")}
  original = copy.deepcopy(gold_trajectory)
  result = replay.replay_gold(gold_trajectory, {"foo": module(read=read)})

  assert result["calls"][0]["result"] == {"value": 42}
  assert "fresh log" in result["calls"][0]["stdout_stderr"]
  assert result["gold_trajectory"]["steps"][0]["code"]["code_output"] != (
      "recorded output"
  )
  assert result["gold_replay"]["executed_steps"] == 1
  assert result["gold_replay"]["status"] == "completed"
  assert gold_trajectory == original


def test_code_assignments_share_a_namespace_with_later_steps():
  updated = []

  def update_document(document_id):
    updated.append(document_id)
    return {"updated": document_id}

  modules = {
      "gridwell_docs": module(
          create_document=lambda: {"id": "new_document"},
          update_document=update_document,
      )
  }
  gold_trajectory = {
      "steps": (
          code_steps("_doc = gridwell_docs.create_document()")
          + [{"text": {"content": "Use the new document."}}]
          + code_steps("gridwell_docs.update_document(_doc['id'])")
      )
  }
  result = replay.replay_gold(gold_trajectory, modules)

  assert updated == ["new_document"]
  assert result["calls"][1]["result"] == {"updated": "new_document"}
  assert result["gold_replay"]["executable_steps"] == 2
  assert result["gold_replay"]["executed_steps"] == 2


def test_mixed_structured_and_code_steps_execute_in_original_order():
  observed = []

  def append(value):
    observed.append(value)
    return len(observed)

  gold_trajectory = {
      "steps": (
          call_steps("foo.append", {"value": "first"})
          + code_steps("foo.append('second')")
          + call_steps("foo_append", {"value": "third"})
      )
  }
  result = replay.replay_gold(gold_trajectory, {"foo": module(append=append)})

  assert observed == ["first", "second", "third"]
  assert [item["result"] for item in result["calls"]] == [1, 2, 3]
  assert result["gold_replay"]["executed_steps"] == 3


@pytest.mark.parametrize(
    "source, exception_type",
    [
        ("raise RuntimeError('bad state')", "RuntimeError"),
        ("'broken", "SyntaxError"),
        ("# comment only", "ValueError"),
    ],
)
def test_code_errors_are_reported_as_execution_errors(source, exception_type):
  result = replay.replay_gold(
      {"steps": code_steps(source)}, {"foo": module(read=lambda: 1)}
  )

  assert result["calls"][0]["status"] == "exception"
  assert result["calls"][0]["result"]["exception_type"] == exception_type
  assert result["gold_replay"]["status"] == "completed_with_errors"
  fresh_output = json.loads(
      result["gold_trajectory"]["steps"][0]["code"]["code_output"]
  )
  assert fresh_output["status"] == "exception"
  assert fresh_output["result"]["exception_type"] == exception_type


def test_structured_tool_error_is_not_hidden_by_later_success():
  def fail():
    raise ValueError("bad argument")

  result = replay.replay_gold(
      {"steps": call_steps("foo.fail") + call_steps("foo.read")},
      {"foo": module(fail=fail, read=lambda: "recovered")},
  )
  assert [entry["status"] for entry in result["calls"]] == [
      "exception",
      "returned",
  ]
  assert result["gold_replay"]["status"] == "completed_with_errors"
  assert result["gold_replay"]["executed_steps"] == 2


@pytest.mark.parametrize(
    "gold_trajectory",
    [
        {"steps": []},
        {"steps": [{"text": {"content": "Already done."}}]},
        {"steps": code_steps("")},
        {"steps": [{"code": {}}]},
    ],
)
def test_missing_executable_gold_is_rejected(gold_trajectory):
  with pytest.raises(ValueError):
    replay.replay_gold(gold_trajectory, {"foo": module(read=lambda: 1)})


def test_missing_response_is_detected_before_any_mutation():
  observed = []
  modules = {"foo": module(append=lambda value: observed.append(value))}
  gold_trajectory = {
      "steps": (
          call_steps("foo.append", {"value": "first"})
          + [{"function_call": {"name": "foo.append", "arguments": {}}}]
      )
  }
  with pytest.raises(ValueError):
    replay.replay_gold(gold_trajectory, modules)
  assert observed == []


def test_dictlike_restore_preserves_exact_state():
  class Store:

    def __init__(self):
      self.values = {"old": [1]}

    def clear(self):
      self.values.clear()

    def update(self, values):
      self.values.update(values)

    def get_db_state(self):
      return self.values

  db = Store()
  modules = {
      "foo": SimpleNamespace(
          SimulationEngine=SimpleNamespace(db=SimpleNamespace(DB=db))
      )
  }
  state = {"foo": {"new": [2]}}
  replay.restore(modules, state)
  assert replay.snapshot(modules) == state
  db.values["new"].append(3)
  assert state == {"foo": {"new": [2]}}


@pytest.fixture
def cli_fixture(tmp_path):
  (tmp_path / "fixture_api.py").write_text(
      "from types import SimpleNamespace\n"
      "DB = {}\n"
      "SimulationEngine = SimpleNamespace(db=SimpleNamespace(DB=DB))\n"
      "__all__ = ['set_value']\n"
      "def set_value(value):\n"
      "  DB['value'] = value\n"
      "  return {'value': value}\n"
  )
  task = {
      "task_id": "synthetic-replay-regression",
      "environment_config": {
          "initialization": {
              "setup_code": (
                  "import fixture_api\n"
                  "fixture_api.DB.clear()\n"
                  "fixture_api.DB.update({'value': 0})\n"
              )
          },
          "available_services": [{"connector": "fixture_api"}],
      },
      "verification": {
          "assertion_code": (
              "import fixture_api\nassert fixture_api.DB['value'] == 1\n"
          )
      },
  }
  env = dict(
      os.environ,
      DATA_REPAIR_OFFLINE="1",
      PYTHONPATH=str(tmp_path),
      MULTIVERSE_API_VERSION=APPROVED_TOOL_VERSION,
      MULTIVERSE_IMAGE_API_VERSION=APPROVED_TOOL_VERSION,
      MULTIVERSE_API_CONTENT_TAR=(
          f"api_runtime/{APPROVED_TOOL_VERSION}/content.tar"
      ),
  )

  def run(mode, payload):
    input_path = tmp_path / f"{mode}_input.json"
    output_path = tmp_path / f"{mode}_output.json"
    input_path.write_text(json.dumps({"task": task, **payload}))
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), mode, str(input_path), str(output_path)],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(output_path.read_text())

  return task, run


@pytest.mark.parametrize("representation", ["dotted", "underscored", "code"])
def test_cli_gold_replay_materializes_the_new_state(
    cli_fixture, representation
):
  task, run = cli_fixture
  if representation == "code":
    steps = code_steps("fixture_api.set_value(1)")
  else:
    sep = "." if representation == "dotted" else "_"
    steps = call_steps(f"fixture_api{sep}set_value", {"value": 1})
  task["gold_trajectories"] = [{"steps": steps}]
  result = run("gold", {})
  assert result["api_version"] == APPROVED_TOOL_VERSION
  assert result["final_state"] == {"fixture_api": {"value": 1}}
  assert result["assertion_verdict"] is True
  assert result["gold_replay"]["executed_steps"] == 1
  assert result["gold_replay"]["status"] == "completed"


def test_cli_saved_state_assertions_compare_old_and_new_code(cli_fixture):
  _, run = cli_fixture
  result = run(
      "assertions",
      {
          "records": [{
              "model": "fixture-model",
              "setup": "bare",
              "final_db_state": {"fixture_api": {"value": 1}},
              "assertion_code": (
                  "import fixture_api\nassert fixture_api.DB['value'] == 0\n"
              ),
          }]
      },
  )
  comparison = result["comparisons"][0]
  assert comparison["old_assertion"]["verdict"] is False
  assert comparison["new_assertion"]["verdict"] is True
  assert comparison["old_assertion"]["state_unchanged"] is True
  assert comparison["new_assertion"]["state_unchanged"] is True


def test_cli_gold_replay_accepts_public_task_schema(cli_fixture):
  from multiverse.schema.task_schema import normalize_task

  task, run = cli_fixture
  task["gold_trajectories"] = [{
      "tool_call_count": "1",
      "steps": call_steps("fixture_api.set_value", {"value": 1}),
  }]
  canonical = normalize_task(task)
  task.clear()
  task.update(canonical)
  result = run("gold", {})
  assert result["task_id"] == "synthetic-replay-regression"
  assert result["assertion_verdict"] is True
  assert result["final_state"] == {"fixture_api": {"value": 1}}


def test_cli_assertion_pass_does_not_hide_a_gold_execution_error(cli_fixture):
  task, run = cli_fixture
  task["gold_trajectories"] = [{
      "steps": (
          call_steps("fixture_api.set_value", {"value": 1})
          + code_steps("'unterminated string")
      )
  }]
  result = run("gold", {})
  assert result["assertion_verdict"] is True
  assert result["gold_replay"]["status"] == "completed_with_errors"
  assert result["gold_replay"]["error_steps"] == [2]
  assert result["gold_replay"]["executed_steps"] == 2
  assert result["calls"][1]["result"]["exception_type"] == "SyntaxError"
