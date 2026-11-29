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

"""Offline replay-contract tests. No connector or LLM is executed."""

import argparse
import copy
import gzip
import json
from pathlib import Path
import subprocess
import sys
import textwrap
from types import SimpleNamespace
from unittest.mock import patch

from multiverse_cli.release import APPROVED_TOOL_VERSION
import pytest

from multiverse.exceptions import UnscoredExecutionError
from multiverse.gold_replay import engine as gold
from multiverse.gold_replay.run import api_content_path
from multiverse.gold_replay.run import load_task
from multiverse.gold_replay.run import main
from multiverse.gold_replay.run import parse_api_version
from multiverse.gold_replay.run import read_api_identity
from multiverse.gold_replay.run import replay_task
from multiverse.gold_replay.run import validate_output_path
from multiverse.gold_replay.verify import joint_outcome


def call(name, arguments=None):
  return {"function_call": {"name": name, "arguments": arguments or {}}}


def response(name, result):
  return {
      "function_call_response": {
          "name": name,
          "arguments": {"result": repr(result)},
      }
  }


def sample(steps):
  return {"gold_trajectories": [{"steps": steps}]}


def test_pairs_responses_by_unique_names_without_reordering_calls():
  batches = gold.gold_call_batches(
      sample([
          call("test_first"),
          call("test_second"),
          response("test_second", {"value": 2}),
          response("test_first", {"value": 1}),
      ])
  )
  assert [c.name for c in batches[0]] == ["test_first", "test_second"]
  assert [c.recorded_response for c in batches[0]] == [
      "{'value': 1}",
      "{'value': 2}",
  ]


@pytest.mark.parametrize(
    "steps",
    [
        [call("test_read")],
        [response("test_read", {})],
        [
            {"code": {"code": "print('unreplayed')"}},
            call("test_read"),
            response("test_read", {}),
        ],
        [call("test_read"), response("test_other", {})],
    ],
)
def test_rejects_invalid_execution_shape(steps):
  with pytest.raises(UnscoredExecutionError):
    gold.gold_call_batches(sample(steps))


def test_calls_dispatcher_in_source_order_and_retains_live_results(monkeypatch):
  calls = gold.gold_call_batches(
      sample([
          call("test_first", {"x": 1.0}),
          call("test_second"),
          response("test_first", {"value": 1}),
          response("test_second", {"value": 2}),
      ])
  )[0]
  seen = []
  monkeypatch.setitem(
      gold.loaded_connector_modules,
      "test",
      SimpleNamespace(first=lambda: None, second=lambda: None),
  )
  monkeypatch.setattr(gold, "tool_arg_coercion_is_live", lambda *_: True)

  def execute(module, function, arguments):
    seen.append((module, function, arguments))
    return {"value": len(seen)}

  monkeypatch.setattr(gold, "execute_func", execute)
  results = gold.replay_gold_batch(
      calls, ["test"], gold.armed_ledger({"test": {}})
  )
  assert [entry[1] for entry in seen] == ["first", "second"]
  assert [item.result for item in results] == [{"value": 1}, {"value": 2}]


@pytest.mark.parametrize("rebound", [False, True])
@pytest.mark.parametrize(
    ("live_result", "expected_kind"),
    [
        (
            gold.EXECUTION_ERROR_PREFIX + " {'ValueError': 'missing item'}.",
            None,
        ),
        (
            gold.EXECUTION_ERROR_PREFIX + "\n  {'ValueError': 'missing item'}.",
            None,
        ),
        (
            gold.EXECUTION_ERROR_PREFIX
            + " {'ValueError': 'permission denied'}.",
            "gold_call_error_diverged",
        ),
        ({"created": True}, "gold_call_result_diverged"),
        ("Created", "gold_call_result_diverged"),
        (None, "gold_call_result_diverged"),
    ],
)
def test_recorded_execution_error_requires_matching_live_error(
    rebound, live_result, expected_kind
):
  recorded = gold.GoldCall(
      name="test_create",
      arguments={},
      batch_index=0,
      call_index=0,
      recorded_response=(
          gold.EXECUTION_ERROR_PREFIX + " {'ValueError': 'missing item'}."
      ),
  )
  divergence = gold.classify_call_divergence(recorded, live_result, rebound)
  if expected_kind is None:
    assert divergence is None
  else:
    if rebound and expected_kind == "gold_call_error_diverged":
      expected_kind = "gold_rebound_call_failed"
    assert divergence is not None
    assert divergence.kind == expected_kind


def test_missing_tool_has_no_task_specific_bypass(monkeypatch):
  monkeypatch.setitem(gold.loaded_connector_modules, "test", SimpleNamespace())
  calls = gold.gold_call_batches(
      sample([call("test_missing"), response("test_missing", "error")])
  )
  with pytest.raises(UnscoredExecutionError, match="does not publish"):
    gold.verify_gold_execution_environment(calls, ["test"])


def test_initial_ids_cannot_be_learned_as_new_objects():
  before = "11111111-1111-4111-8111-111111111111"
  after = "22222222-2222-4222-8222-222222222222"
  ledger = gold.armed_ledger({"test": {"id": before}})
  gold.learn_identifier_bindings(repr({"id": before}), {"id": after}, ledger)
  assert before not in ledger.bindings
  assert any(r.reason == "initial_state_value" for r in ledger.refusals)


def test_assertion_program_errors_are_not_assertion_failures():
  from multiverse.utils.notebook_utils import execute_assertion_code

  outcome = execute_assertion_code(
      "assert False, 'wrong'", raise_program_errors=True
  )
  assert outcome == (False, "wrong", 1)
  with pytest.raises(ValueError, match="bug"):
    execute_assertion_code("raise ValueError('bug')", raise_program_errors=True)


def test_output_cannot_pollute_dataset_or_overwrite(tmp_path):
  dataset = tmp_path / "dataset"
  dataset.mkdir()
  source = dataset / "ST.parquet"
  source.touch()
  with pytest.raises(ValueError):
    validate_output_path(source, dataset / "results")
  with pytest.raises(ValueError):
    validate_output_path(dataset, dataset / "results")
  output = tmp_path / "results"
  output.mkdir()
  with pytest.raises(FileExistsError):
    validate_output_path(source, output)
  validate_output_path(source, tmp_path / "new_results")


def _read_task(task_id: str, result: str = "{}", calls: int = 1) -> dict:
  """A task whose gold trajectory reads once per call and gets `result`."""
  steps = []
  for _ in range(calls):
    steps.append({"function_call": {"name": "test_read"}})
    steps.append({
        "function_call_response": {
            "name": "test_read",
            "arguments": {"result": result},
        }
    })
  return {"task_id": task_id, "gold_trajectories": [{"steps": steps}]}


def test_dataset_inspection_has_no_execution_and_preserves_dataset(
    tmp_path, monkeypatch, capsys
):
  from multiverse.benchmark.tasks import write_tasks

  monkeypatch.delenv("MULTIVERSE_API_CONTENT_TAR", raising=False)
  monkeypatch.delenv("MULTIVERSE_API_CONTENT_SHA256", raising=False)
  path = tmp_path / "ST.parquet"
  write_tasks(str(path), [_read_task("synthetic")])
  before = path.read_bytes()
  with (
      patch(
          "multiverse.gold_replay.run.replay_task",
          side_effect=AssertionError("must not execute"),
      ),
      patch(
          "multiverse.gold_replay.run.read_api_identity",
          side_effect=AssertionError("inspection must not read image identity"),
      ),
  ):
    assert (
        main([
            "--input",
            str(path),
            "--index",
            "0",
            "--family",
            "ST",
        ])
        == 0
    )
  inspection = json.loads(capsys.readouterr().out)
  assert inspection["requested_api_version"] == APPROVED_TOOL_VERSION
  assert path.read_bytes() == before
  assert list(tmp_path.iterdir()) == [path]
  assert load_task(path, 0)["sample_id"] == "00000_synthetic"
  with pytest.raises(ValueError):
    load_task(path, -1)


def test_dataset_inspection_accepts_new_and_modified_datasets_without_manifest(
    tmp_path,
):
  # A fresh process, as separate CLI invocations would be.
  result = subprocess.run(
      [
          sys.executable,
          "-c",
          textwrap.dedent("""\
              from pathlib import Path
              import sys
              from unittest.mock import patch
              from multiverse.benchmark.tasks import write_tasks
              from multiverse.gold_replay.run import main

              directory = sys.argv[1]
              root = Path(directory)
              steps = []
              task = {"gold_trajectories": [{"steps": steps}]}
              path = root / "user-authored.parquet"
              previous_bytes = None
              with (
                  patch("multiverse.gold_replay.run.replay_task",
                        side_effect=AssertionError("must not execute")),
                  patch("multiverse.gold_replay.run.read_api_identity",
                        side_effect=AssertionError("must not require image")),
              ):
                  for revision in (1, 2):
                      task["task_id"] = f"authored-{root.name}-{revision}"
                      steps.append({"function_call": {"name": "custom_read"}})
                      steps.append({"function_call_response": {
                          "name": "custom_read",
                          "arguments": {
                              "result": repr({"revision": revision}),
                          },
                      }})
                      write_tasks(str(path), [task])
                      current_bytes = path.read_bytes()
                      assert current_bytes != previous_bytes
                      assert list(root.iterdir()) == [path]
                      assert main([
                          "--input", str(path),
                          "--index", "0", "--family", "ST",
                      ]) == 0
                      assert path.read_bytes() == current_bytes
                      assert list(root.iterdir()) == [path]
                      previous_bytes = current_bytes
              """),
          str(tmp_path),
      ],
      capture_output=True,
      text=True,
      timeout=30,
  )
  assert result.returncode == 0, result.stderr
  inspections = [json.loads(line) for line in result.stdout.splitlines()]
  assert len(inspections) == 2
  for revision, inspection in enumerate(inspections, start=1):
    assert inspection["executed"] is False
    assert inspection["sample_id"] == (
        f"00000_authored-{tmp_path.name}-{revision}"
    )
    assert inspection["calls"] == revision
    assert inspection["batches"] == revision


@pytest.mark.parametrize("prefix", ["", "V", "v"])
@pytest.mark.parametrize("version", ["1.0.0", "1.1.0"])
def test_parse_api_version_accepts_optional_prefix(prefix, version):
  assert parse_api_version(f"{prefix}{version}") == f"v{version}"


@pytest.mark.parametrize(
    "value",
    ["", "latest", "27", "0..27", "0.1/../../27", "0.1.27.debranded", " 0.1"],
)
def test_parse_api_version_rejects_non_numeric_releases(value):
  with pytest.raises(
      argparse.ArgumentTypeError, match="Unsupported API release"
  ):
    parse_api_version(value)


@pytest.mark.parametrize("version", ["v1.0.0", "v1.1.0"])
def test_read_api_identity_binds_version_and_archive_path(version):
  expected_path = f"api_runtime/{version}/content.tar"
  assert api_content_path(version) == expected_path
  assert read_api_identity(
      version,
      {
          "MULTIVERSE_API_CONTENT_TAR": expected_path,
          "MULTIVERSE_IMAGE_API_VERSION": version,
      },
  ) == {
      "api_version": version,
      "api_content_tar": expected_path,
  }


@pytest.mark.parametrize("version", ["v0.9.9", "v2.0.0"])
def test_other_api_releases_are_rejected(version):
  with pytest.raises(ValueError, match="Unsupported API release"):
    api_content_path(version)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"MULTIVERSE_API_CONTENT_TAR": None}, "missing"),
        (
            {
                "MULTIVERSE_API_CONTENT_TAR": (
                    "elsewhere/api_runtime/content.tar"
                ),
            },
            "does not match",
        ),
        (
            {
                "MULTIVERSE_API_CONTENT_TAR": "api_runtime/v9.9.9/content.tar",
            },
            "does not match",
        ),
    ],
)
def test_invalid_image_identity_rejects_before_calls_or_output(
    tmp_path, monkeypatch, capsys, overrides, message
):
  from multiverse.execution import task_runtime

  environment = {
      "MULTIVERSE_API_CONTENT_TAR": api_content_path(),
      "MULTIVERSE_IMAGE_API_VERSION": APPROVED_TOOL_VERSION,
      **overrides,
  }
  for name, value in environment.items():
    if value is None:
      monkeypatch.delenv(name, raising=False)
    else:
      monkeypatch.setenv(name, value)
  monkeypatch.setattr(
      "multiverse.gold_replay.run.load_task",
      lambda *_a, **_k: pytest.fail(
          "must validate identity before loading task"
      ),
  )
  monkeypatch.setattr(
      "multiverse.gold_replay.run.replay_task",
      lambda *_a, **_k: pytest.fail("must not start replay"),
  )
  monkeypatch.setattr(
      task_runtime,
      "prepare_task_runtime",
      lambda *_a, **_k: pytest.fail("must not prepare task"),
  )
  monkeypatch.setattr(
      gold, "execute_func", lambda *_a, **_k: pytest.fail("must not call APIs")
  )
  output = tmp_path / "results"
  with pytest.raises(SystemExit) as error:
    main([
        "--input",
        str(tmp_path / "dataset" / "ST.parquet"),
        "--index",
        "0",
        "--family",
        "ST",
        "--execute",
        "--output_dir",
        str(output),
    ])
  assert error.value.code == 2
  assert message in capsys.readouterr().err
  with pytest.raises(ValueError, match=message):
    # The imported function exercises the direct entry point as well.
    replay_task({}, SimpleNamespace(), output)
  assert list(tmp_path.iterdir()) == []


def test_joint_result_requires_all_applicable_scores():
  assert joint_outcome({"final_assertion_outcome": True}, ["dblevel"]) is None
  assert (
      joint_outcome(
          {"final_assertion_outcome": True, "verifier_dblevel_outcome": False},
          ["dblevel"],
      )
      is False
  )
  assert (
      joint_outcome(
          {"final_assertion_outcome": True, "verifier_dblevel_outcome": True},
          ["dblevel"],
      )
      is True
  )


@pytest.mark.parametrize(
    "mode",
    [
        "pass",
        "assertion_failure",
        "tool_error",
        "invalid_group",
        "matching_recorded_error",
        "recorded_error_became_success",
        "recorded_error_changed",
    ],
)
def test_worker_persists_synthetic_success_and_failure_without_models(
    tmp_path, monkeypatch, mode
):
  # All environmental seams are mocked. These are not dataset replays.
  from multiverse import config
  from multiverse.execution import engine
  from multiverse.execution import evaluation_state
  from multiverse.execution import task_runtime
  from multiverse.providers.model_factory import ModelFactory
  from multiverse.verification import result_preparation

  content_tar = api_content_path()
  monkeypatch.setenv("MULTIVERSE_API_CONTENT_TAR", content_tar)
  monkeypatch.setenv("MULTIVERSE_IMAGE_API_VERSION", APPROVED_TOOL_VERSION)
  identity = {
      "api_version": APPROVED_TOOL_VERSION,
      "api_content_tar": content_tar,
  }
  monkeypatch.setattr(config, "CONTENT_DIR", Path("/content"))
  original_is_file = Path.is_file
  monkeypatch.setattr(
      Path, "is_file", lambda p: p == Path("/.dockerenv") or original_is_file(p)
  )
  monkeypatch.setattr(
      ModelFactory,
      "get_llm",
      lambda *_a, **_k: pytest.fail("must not create a model"),
  )
  runtime = SimpleNamespace(
      modules=["test"],
      final_assertion_cells=[
          "assert False, 'wrong final state'"
          if mode == "assertion_failure"
          else "assert True"
      ],
  )

  def prepare(*_a, **kwargs):
    assert kwargs["agent_type"] == "gold_replay"
    evaluation_state.evaluation_data.update(
        query="Synthetic unit test", rubrics=[], gold_db_diff=[]
    )
    return runtime

  monkeypatch.setattr(task_runtime, "prepare_task_runtime", prepare)

  class Orchestrator:

    def __init__(self, *_):
      pass

    def _capture_db_state(self, *_):
      return {"test": {"value": 0}}

    def _freeze_final_db_state(self, data):
      data["final_db_state"] = {"test": {"value": 1}}

  monkeypatch.setattr(engine, "EvaluationOrchestrator", Orchestrator)
  monkeypatch.setattr(
      result_preparation, "prepare_inference_inputs", lambda *_a, **_k: None
  )
  monkeypatch.setitem(
      gold.loaded_connector_modules, "test", SimpleNamespace(read=lambda: None)
  )

  def execute(*_):
    if mode == "tool_error":
      raise RuntimeError("synthetic dispatcher error")
    if mode == "matching_recorded_error":
      return gold.EXECUTION_ERROR_PREFIX + " {'ValueError': 'missing item'}."
    if mode == "recorded_error_changed":
      return (
          gold.EXECUTION_ERROR_PREFIX + " {'ValueError': 'permission denied'}."
      )
    return {"value": 1}

  monkeypatch.setattr(gold, "execute_func", execute)
  steps = [
      call("test_read"),
      response("test_read", {"value": 1}),
      {"text": {"role": "AGENT", "content": "Done"}},
  ]
  if mode == "invalid_group":
    steps[0]["assistant_message_id"] = 1
  if mode in (
      "matching_recorded_error",
      "recorded_error_became_success",
      "recorded_error_changed",
  ):
    steps[1]["function_call_response"]["arguments"]["result"] = (
        gold.EXECUTION_ERROR_PREFIX + " {'ValueError': 'missing item'}."
    )
  task = sample(steps)
  task.update(sample_id="00000_synthetic", task_id="synthetic")
  args = SimpleNamespace(
      family="ST",
      action_model="gemini_3_flash",
      user_simulator_model="gemini_3_1_pro_high",
      input=tmp_path / "data" / "ST.parquet",
  )
  output = tmp_path / mode
  output.mkdir()
  saved = copy.deepcopy(evaluation_state.evaluation_data)
  evaluation_state.evaluation_data.clear()
  try:
    result = replay_task(task, args, output)
  finally:
    evaluation_state.evaluation_data.clear()
    evaluation_state.evaluation_data.update(saved)
  expected = {
      "pass": "PASS",
      "matching_recorded_error": "PASS",
      "assertion_failure": "FAIL",
  }.get(mode, "ERROR")
  assert result["verdict"] == expected
  persisted_result = json.loads((output / "result.json").read_text())
  assert persisted_result["verdict"] == expected
  assert {key: persisted_result[key] for key in identity} == identity
  assert (output / "evidence.json.gz").is_file()
  if mode in ("pass", "assertion_failure", "matching_recorded_error"):
    assert result["score_eligible"] is True
    inputs = json.loads(
        gzip.decompress((output / "score_inputs.json.gz").read_bytes())
    )
    assert (
        inputs["gold_replay_provenance"]["source_format"]
        == "dataset_assistant_message_id"
    )
    assert inputs["number_of_model_calls"] == 0
    assert {key: inputs[key] for key in identity} == identity
    assert {
        key: inputs["gold_replay_provenance"][key] for key in identity
    } == identity
  else:
    assert result["score_eligible"] is False
    if mode in ("recorded_error_became_success", "recorded_error_changed"):
      assert result["replay_complete"] is True
      assert result["replay_faithful"] is False
      assert result["final_assertion_outcome"] is True
      assert len(result["diverged_calls"]) == 1


def test_judge_inspection_does_not_call_judges_or_write(tmp_path, monkeypatch):
  from multiverse.gold_replay.verify import main as judge_main
  from multiverse.verification import scoring

  payload = {
      "sample_id": "00000_synthetic",
      "trajectory": [],
      "gold_replay_provenance": {
          "source_format": "dataset_assistant_message_id",
          "score_eligible": True,
      },
  }
  path = tmp_path / "score_inputs.json"
  path.write_text(json.dumps(payload))
  before = path.read_bytes()
  monkeypatch.setattr(
      scoring,
      "verify_prepared_result",
      lambda *_a, **_k: pytest.fail("must not call judges"),
  )
  assert judge_main(["--input", str(path)]) == 0
  assert path.read_bytes() == before
  assert list(tmp_path.iterdir()) == [path]
