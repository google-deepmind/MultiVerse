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

"""Canary metadata never reaches model inputs or runtime payloads."""

import copy
from dataclasses import asdict
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from multiverse.benchmark.scheduler import _sample_identity
from multiverse.execution import task_runtime
from multiverse.execution.prompt_composition import build_action_system_prompt_from_sample
from multiverse.execution.task_preparation import prepare_task
from multiverse.harnesses.common import lifecycle
from multiverse.results.inference_identity import sample_input_digests_from_object
from multiverse.tool_server.harness_server import extract_db_init_code
from multiverse.tool_server.harness_server import extract_modules
from multiverse.utils.gold_budget import simulate_trajectory
from multiverse.verification.result_preparation import _authoritative_scoring_context

CANARY = "MULTIVERSE_CANARY_TEST_ONLY_not-a-real-release-marker"


def _tasks(multiturn, instruction_following):
  current = {
      "task_id": "schema-fixture",
      "contamination_canary": CANARY,
      "user_simulation_metadata": {
          "query": "Send the update",
          "expected_outcome": "The update was sent",
          "global_context_variables": "Timezone: UTC",
      },
      "environment_config": {
          "available_services": [{"connector": "SLICK"}],
          "initialization": {"setup_code": "seed()"},
      },
      "verification": {
          "assertion_code": "assert final",
          "gold_db_diff": '{"message": "sent"}',
          "reference_response": "Done",
          "rubrics": [{"rubric": "Send the update", "rubric_verifier": "DB"}],
      },
      "gold_trajectories": [{
          "tool_call_count": "1",
          "steps": [{"text": {"role": "AGENT", "content": "Done"}}],
      }],
  }
  if multiturn:
    current["user_simulation_metadata"]["user_goals"] = [{
        "goal": "Send it to the chosen channel",
        "hidden_information": {
            "channel": "general",
            # Arbitrary user data shares a key with the simulator label.
            "initial_query": "a literal map key",
        },
    }]
  if instruction_following:
    current["environment_config"]["developer_instruction"] = {
        "instruction_text": "Use the chosen channel.",
        "developer_instruction_chunks": [{
            "instruction": "Use the chosen channel.",
            "applicable": True,
            "rubrics": [{
                "rubric": "Use general",
                "rubric_verifier": "TRACE",
                "applicable": True,
            }],
        }],
    }
  unmarked = copy.deepcopy(current)
  unmarked.pop("contamination_canary")
  return unmarked, current


@pytest.mark.parametrize(
    "multiturn,instruction_following",
    [(False, False), (False, True), (True, False), (True, True)],
)
def test_canary_does_not_change_model_inputs(
    monkeypatch, tmp_path, multiturn, instruction_following
):
  unmarked, current = _tasks(multiturn, instruction_following)
  originals = copy.deepcopy((unmarked, current))
  assert prepare_task(unmarked) == prepare_task(current)
  prompts = [
      build_action_system_prompt_from_sample(
          task, model_name="gemini", include_developer_instruction=True
      )
      for task in (unmarked, current)
  ]
  assert prompts[0] == prompts[1]
  assert CANARY not in prompts[1]

  monkeypatch.setattr(task_runtime, "EnvironmentRuntime", MagicMock())
  monkeypatch.setattr(task_runtime, "SchemaProcessor", MagicMock())
  monkeypatch.setattr(task_runtime, "evaluation_data", {})
  monkeypatch.setattr(
      task_runtime,
      "get_model_configuration",
      lambda _model: SimpleNamespace(supports_thinking=False),
  )
  monkeypatch.setenv("MULTIVERSE_SIMULATION_LOCAL_DATETIME", "preexisting")
  runtimes = []
  results = []
  for task in (unmarked, current):
    task_runtime.evaluation_data.clear()
    runtime = task_runtime.TaskRuntimePreparer("gemini", task).prepare(
        "gemini", agent_type="gold_replay"
    )
    runtimes.append(asdict(runtime))
    results.append(copy.deepcopy(task_runtime.evaluation_data))
  assert runtimes[0] == runtimes[1]
  assert results[0] == results[1]
  assert results[1]["sample_id"] == "schema-fixture"
  assert results[1]["reference_response"] == "Done"
  assert results[1]["available_services"] == ["slick"]
  assert results[1]["assertion_code"] == "assert final"
  assert results[1]["gold_diff"] == {"message": "sent"}
  assert CANARY not in json.dumps([runtimes, results])
  if multiturn:
    briefing = runtimes[1]["multi_turn_configuration"][
        "formatted_user_agent_initial_prompt"
    ]
    assert '"initial_query": "Send the update"' in briefing
    assert '"initial_query": "a literal map key"' in briefing

  contexts = []
  for index, task in enumerate((unmarked, current)):
    path = tmp_path / f"source-{index}.json"
    path.write_text(json.dumps(task))
    _, digest = sample_input_digests_from_object(task)
    contexts.append(
        _authoritative_scoring_context(
            str(path), expected_sample_scoring_sha256=digest
        )
    )
  assert contexts[0] == contexts[1]
  assert CANARY not in json.dumps(contexts[1])
  assert (unmarked, current) == originals


def test_harness_bootstrap_excludes_canary(monkeypatch, tmp_path):
  unmarked, current = _tasks(True, True)
  payloads = []
  for index, task in enumerate((unmarked, current)):
    source = tmp_path / f"source-{index}.json"
    source.write_text(json.dumps(task))
    directory = tmp_path / f"runtime-{index}"
    directory.mkdir()
    monkeypatch.setattr(
        lifecycle, "create_managed_workspace", lambda _kind: str(directory)
    )
    _, payload_path = lifecycle._write_harness_runtime_sample(str(source))
    payload = json.loads(Path(payload_path).read_text())
    payloads.append(payload)
    assert set(payload["environment_config"]) == {
        "available_services",
        "initialization",
    }
    assert payload["environment_config"]["initialization"] == {
        "setup_code": "seed()"
    }
    assert CANARY not in json.dumps(payload)
    assert "verification" not in payload
    assert "gold_trajectories" not in payload
    assert extract_modules(payload) == extract_modules(task) == ["slick"]
    assert (
        extract_db_init_code(payload)
        == extract_db_init_code(task)
        == "import os\nseed()"
    )
  assert payloads[0] == payloads[1]


def test_canary_of_a_result_record_stays_out_of_verifier_requests(monkeypatch):
  """Scoring a published result sends named fields, never its canary."""
  from multiverse.verification import evaluator
  from multiverse.verification import instruction_following
  from multiverse.verification import scoring

  result = {
      "sample_id": "schema-fixture",
      "model_name": "model",
      # A published result carries the canary of its task.
      "contamination_canary": CANARY,
      "query": "Send the update",
      "trajectory": [
          {"type": "ai", "data": {"content": "The agent sent the update"}}
      ],
      "initial_db_state": {"slick": {"messages": []}},
      "final_db_state": {"slick": {"messages": ["sent"]}},
      "gold_diff": {"message": "sent"},
      "reference_response": "Done",
      "final_response_text": "The update is sent",
      "developer_instruction_text": "Use the chosen channel.",
      "developer_instructions": [{
          "instruction": "Use the chosen channel.",
          "applicable": True,
          "rubrics": [{"rubric": "Use general", "applicable": True}],
      }],
      "rubrics": {
          "DB": ["Send the update"],
          "TRACE": ["Use general"],
          "FINAL_RESPONSE": [],
      },
      "multiturn_info": "Goal: send it to the chosen channel",
  }
  requests = []

  def judge(_client, messages, **_options):
    text = "\n".join(str(message.content) for message in messages)
    requests.append(text)
    if "responses_are_same" in text:
      return '{"responses_are_same": true}'
    if "SATISFIES_ALL_EXPECTATIONS" in text:
      return "Evaluation: SATISFIES_ALL_EXPECTATIONS"
    return "Evaluation: CORRECT_CHANGES"

  for module in (evaluator, instruction_following):
    monkeypatch.setattr(module.ModelFactory, "get_llm", lambda _name: object())
    monkeypatch.setattr(module, "invoke_with_retry", judge)
    monkeypatch.setattr(module, "get_text_from_response", lambda text: text)
  monkeypatch.setattr(evaluator.EnvConfig, "load", lambda _path: None)

  scored = scoring._run_verifiers_inplace(result, "model", "verifier")

  assert scored is True
  assert result["verifier_dblevel_outcome"] is True
  assert result["verifier_final_response_outcome"] is True
  assert result["verifier_instruction_outcome"] is True
  # One request per verifier, each with the task text and without the canary.
  assert len(requests) == 3
  assert all("Send the update" in request for request in requests)
  assert CANARY not in json.dumps(requests)
  assert result["contamination_canary"] == CANARY


def test_gold_reporting_and_scheduler_identity_use_task_fields(
    tmp_path,
):
  unmarked, current = _tasks(False, False)
  estimates = []
  for index, task in enumerate((unmarked, current)):
    estimates.append(
        simulate_trajectory(
            task, count=len, system_text="system", schema_json="[]"
        )
    )
    path = tmp_path / f"source-{index}.json"
    path.write_text(json.dumps(task))
    assert _sample_identity(str(path), 7) == ("schema-fixture", 7)
  assert estimates[0] == estimates[1]
  assert estimates[1]["model_calls"] == 1
  assert estimates[1]["tool_calls"] == 1


@pytest.mark.parametrize("stored, expected", [("8", 8), (None, None)])
def test_code_trajectory_uses_the_recorded_tool_count(stored, expected):
  _, task = _tasks(False, False)
  gold = {"steps": [{"code": {"code": "pass", "code_output": ""}}]}
  if stored is not None:
    gold["tool_call_count"] = stored
  task["gold_trajectories"] = [gold]
  assert (
      simulate_trajectory(
          task, count=len, system_text="system", schema_json="[]"
      )["tool_calls"]
      == expected
  )


def test_parallel_gold_tool_calls_share_one_model_call():
  _, task = _tasks(False, False)
  task["gold_trajectories"] = [{
      "steps": [
          {"function_call": {"name": name, "arguments": {}}}
          for name in ("slick_read", "clock_read", "gridwell_mail_search")
      ],
  }]

  estimate = simulate_trajectory(
      task, count=len, system_text="system", schema_json="[]"
  )

  assert estimate["model_calls"] == 1
  assert estimate["tool_calls"] == 3


def test_canary_remains_part_of_generic_task_identity():
  _, current = _tasks(False, False)
  without_canary = copy.deepcopy(current)
  without_canary.pop("contamination_canary")
  marked = sample_input_digests_from_object(current)
  unmarked = sample_input_digests_from_object(without_canary)
  assert marked[0] != unmarked[0]
  assert marked[1] != unmarked[1]
