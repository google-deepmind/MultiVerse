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

"""Tests of a run that has no case left to run with its vLLM model."""

from __future__ import annotations

import json
import os
from types import SimpleNamespace
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest

from multiverse import config as multiverse_config
from multiverse.benchmark import runner as runner_mod
from multiverse.benchmark.run_plan import RunPlan
from multiverse.exceptions import SetupInfrastructureError
from multiverse.results.metadata import run_snapshot_path
from multiverse.results.paths import result_filename

SERVED_MODEL = "qwen3.6-35b-a3b-fp8"
ACTION_MODEL = f"vllm/{SERVED_MODEL}"
EVAL_NAME = "local-eval"
IMAGE = "sha256:" + "a" * 64


def _plan(**changes) -> RunPlan:
  return RunPlan(**{
      "eval_name": EVAL_NAME,
      "input_path": "/datasets/tasks.parquet",
      "sample_selector": None,
      "agent": "bare_harness_agent",
      "harness": None,
      "action_models": (ACTION_MODEL,),
      "user_simulator_model": "gemini_3_5_flash",
      "verifier_model": "gemini_3_5_flash",
      "image_name": "eval-image",
      "tool_version": "v1.0.0",
      "vllm_profile": "local",
      **changes,
  })


def _routing(fingerprint_character: str = "b") -> dict:
  return {
      "schema_version": 1,
      "provider": "vllm",
      "profile": "local",
      "trust": "user_managed_unattested",
      "configured_models": [SERVED_MODEL],
      "endpoints": [{
          "configured_models": [SERVED_MODEL],
          "reported_model_count": 1,
      }],
      "fingerprint": fingerprint_character * 64,
  }


def _model_name(routing: dict) -> str:
  """The name that the results of a route record as their model."""
  return f"vllm_local_{SERVED_MODEL}__{routing['fingerprint'][:12]}"


def _store_run(results_dir, run_ts: str, routing: dict | None) -> None:
  """Writes the metadata of a run of the evaluation, as the runner does."""
  path = run_snapshot_path(str(results_dir), EVAL_NAME, run_ts)
  os.makedirs(os.path.dirname(path), exist_ok=True)
  record = {"run_ts": run_ts}
  if routing is not None:
    record["vllm_routing"] = routing
  with open(path, "w", encoding="utf-8") as snapshot:
    json.dump(record, snapshot)


def _store_result(results_dir, run_ts: str, model_name: str) -> None:
  folder = os.path.join(str(results_dir), EVAL_NAME)
  os.makedirs(folder, exist_ok=True)
  path = os.path.join(folder, result_filename("00012_case", run_ts))
  with open(path, "w", encoding="utf-8") as result:
    json.dump({"sample_id": "00012_case", "model_name": model_name}, result)


@pytest.fixture(name="results_dir")
def _results_dir(tmp_path, monkeypatch):
  monkeypatch.setattr(multiverse_config, "RESULTS_DIR", str(tmp_path))
  return tmp_path


def test_the_route_of_the_stored_results_is_read_from_the_run_records(
    results_dir,
):
  routing = _routing()
  _store_run(results_dir, "20260727_000000", routing)
  _store_result(results_dir, "20260727_000000", _model_name(routing))

  assert runner_mod._stored_vllm_routing(_plan()) == routing


def test_a_folder_without_results_has_no_stored_route(results_dir):
  # A run that stopped before its first result left its metadata only.
  _store_run(results_dir, "20260727_000000", _routing())

  assert runner_mod._stored_vllm_routing(_plan()) is None


def test_the_stored_route_is_the_one_that_the_results_name(results_dir):
  routing = _routing("b")
  _store_run(results_dir, "20260727_000000", routing)
  _store_result(results_dir, "20260727_000000", _model_name(routing))
  # Later starts that wrote no result: one without a route, one of another.
  _store_run(results_dir, "20260728_000000", None)
  _store_run(results_dir, "20260729_000000", _routing("c"))

  assert runner_mod._stored_vllm_routing(_plan()) == routing


def test_results_of_a_route_without_a_record_give_no_stored_route(results_dir):
  _store_run(results_dir, "20260727_000000", _routing("c"))
  _store_result(results_dir, "20260727_000000", _model_name(_routing("b")))

  assert runner_mod._stored_vllm_routing(_plan()) is None


def test_a_run_without_a_vllm_model_has_no_stored_route(results_dir):
  plan = _plan(action_models=("gemini_3_5_flash",), vllm_profile=None)
  _store_run(results_dir, "20260727_000000", _routing())
  _store_result(results_dir, "20260727_000000", "gemini-3.5-flash")

  assert runner_mod._stored_vllm_routing(plan) is None


def test_a_verifier_served_by_vllm_needs_the_server(results_dir):
  routing = _routing()
  _store_run(results_dir, "20260727_000000", routing)
  _store_result(results_dir, "20260727_000000", _model_name(routing))

  # Scoring calls the verifier, so its server has to answer.
  plan = _plan(verifier_model="vllm/qwen3.6-35b-a3b")

  assert runner_mod._stored_vllm_routing(plan) is None


def _cases_looked_at(results_dir, cases, *, limit=None):
  """Asks whether a case needs the model; returns the answer and the calls.

  `cases` maps the sample ID of each selected case to whether the scheduler
  runs it with the model, or to None when it schedules nothing for it.
  """
  routing = _routing()
  calls = []

  def build_schedule(sample_files, plan, **arguments):
    (sample_file,) = sample_files
    calls.append(
        SimpleNamespace(
            sample_id=os.path.basename(sample_file)[: -len(".json")],
            arguments=arguments,
            stage_root_exists=os.path.isdir(arguments["stage_run_root"]),
        )
    )
    runs = cases[calls[-1].sample_id]
    return SimpleNamespace(
        tasks=() if runs is None else (SimpleNamespace(do_inference=runs),)
    )

  sample_files = [
      os.path.join(str(results_dir), f"{sample_id}.json") for sample_id in cases
  ]
  with (
      patch.object(
          runner_mod,
          "_run_metadata_record",
          return_value={"dataset_sha256": "d" * 64, "vllm_routing": routing},
      ) as record,
      patch.object(
          runner_mod, "_run_input_evidence_complete", return_value=True
      ),
      patch.object(
          runner_mod, "_materialize_selected_samples", return_value=sample_files
      ) as materialize,
      patch.object(
          runner_mod,
          "_resume_checks",
          return_value={"inference_identities": {}},
      ),
      patch.object(runner_mod, "build_schedule", side_effect=build_schedule),
  ):
    needed = runner_mod._a_case_needs_the_model(
        _plan(),
        SimpleNamespace(force_score=False, limit=limit),
        routing,
        {"harness_execution": None},
    )
  # The record of the run is built for the stored route and is not written.
  assert record.call_args.kwargs == {
      "vllm_routing": routing,
      "harness_execution": None,
  }
  assert materialize.call_args.kwargs == {"limit": limit}
  return needed, calls


def _store_result_of(results_dir, sample_id: str, size: int) -> None:
  folder = os.path.join(str(results_dir), EVAL_NAME)
  os.makedirs(folder, exist_ok=True)
  path = os.path.join(folder, result_filename(sample_id, "20260727_000000"))
  with open(path, "w", encoding="utf-8") as result:
    result.write("x" * size)


def test_no_case_needs_the_model_when_every_case_is_scored_or_reused(
    results_dir,
):
  cases = {"00001_scored": None, "00002_to_score": False}
  for sample_id in cases:
    _store_result_of(results_dir, sample_id, 100)

  needed, calls = _cases_looked_at(results_dir, cases, limit=2)

  assert needed is False
  assert sorted(call.sample_id for call in calls) == sorted(cases)
  arguments = calls[0].arguments
  # Nothing is deleted, nothing is printed, and nothing staged is kept.
  assert arguments["force"] is False
  assert arguments["force_score"] is False
  assert arguments["output"]("a line of the scheduler") is None
  assert arguments["resolved_model_names"] == {
      ACTION_MODEL: _model_name(_routing())
  }
  assert arguments["inference_identities"] == {}
  assert calls[0].stage_root_exists
  assert not os.path.exists(arguments["stage_run_root"])


def test_the_first_case_that_needs_the_model_ends_the_search(results_dir):
  cases = {
      "00001_large": False,
      "00002_missing": True,
      "00003_skip": True,
      "00004_small": False,
  }
  _store_result_of(results_dir, "00001_large", 5000)
  _store_result_of(results_dir, "00003_skip", 10)
  _store_result_of(results_dir, "00004_small", 500)

  needed, calls = _cases_looked_at(results_dir, cases)

  assert needed is True
  # The case without a result is looked at first, and no large result of a
  # finished case is read to learn that the run has a case left.
  assert [call.sample_id for call in calls] == ["00002_missing"]


def test_cases_with_small_results_are_looked_at_before_large_ones(results_dir):
  cases = {"00001_large": False, "00003_skip": True, "00004_small": False}
  _store_result_of(results_dir, "00001_large", 5000)
  _store_result_of(results_dir, "00003_skip", 10)
  _store_result_of(results_dir, "00004_small", 500)

  needed, calls = _cases_looked_at(results_dir, cases)

  assert needed is True
  assert [call.sample_id for call in calls] == ["00003_skip"]


def test_scoring_stored_results_again_runs_no_case():
  with patch.object(runner_mod, "build_schedule") as build_schedule:
    needed = runner_mod._a_case_needs_the_model(
        _plan(), SimpleNamespace(force_score=True, limit=None), _routing(), {}
    )

  assert needed is False
  build_schedule.assert_not_called()


def test_a_run_whose_inputs_cannot_be_recorded_asks_the_server():
  with (
      patch.object(runner_mod, "_run_metadata_record", return_value={}),
      patch.object(
          runner_mod, "_run_input_evidence_complete", return_value=False
      ),
      patch.object(runner_mod, "build_schedule") as build_schedule,
  ):
    needed = runner_mod._a_case_needs_the_model(
        _plan(), SimpleNamespace(force_score=False, limit=None), _routing(), {}
    )

  # The run stops on its inputs after the check, as it did before.
  assert needed is True
  build_schedule.assert_not_called()


class _StopAfterMetadata(Exception):
  pass


def _run_main(monkeypatch, *, stored, needs_the_model, live=None, force=False):
  """Runs the runner up to its run metadata and returns what it called."""
  # main installs the selected profile; restore the caller's environment.
  monkeypatch.delenv("MULTIVERSE_VLLM_PROFILE", raising=False)
  plan = _plan()
  args = SimpleNamespace(
      harness=None,
      input=plan.input_path,
      eval_name=plan.eval_name,
      action_model=ACTION_MODEL,
      user_simulator_model=plan.user_simulator_model,
      verifier_model=plan.verifier_model,
      samples=None,
      image_name=IMAGE,
      vllm_profile="local",
      force=force,
      force_score=False,
      limit=None,
  )
  with (
      patch.object(
          runner_mod.sample_extraction,
          "resolve_input_reference",
          return_value=plan.input_path,
      ),
      patch.object(runner_mod, "_preflight_sample_selection"),
      patch.object(runner_mod.RunPlan, "from_args", return_value=plan),
      patch.object(
          runner_mod, "create_credential_snapshot", return_value=MagicMock()
      ),
      patch.object(runner_mod, "install_credential_snapshot"),
      patch.object(
          runner_mod, "_stored_vllm_routing", return_value=stored
      ) as stored_routing,
      patch.object(
          runner_mod, "_a_case_needs_the_model", return_value=needs_the_model
      ) as case_needs_the_model,
      patch.object(
          runner_mod,
          "preflight_selected_vllm",
          **(
              {"side_effect": live}
              if isinstance(live, Exception)
              else {"return_value": live}
          ),
      ) as server_check,
      patch.object(runner_mod, "cleanup_orphan_containers"),
      patch.object(runner_mod, "_validate_runtime_api_image"),
      patch.object(runner_mod, "configure_runtime_images"),
      patch.object(
          runner_mod, "_write_run_metadata", side_effect=_StopAfterMetadata
      ) as write_metadata,
  ):
    try:
      runner_mod.main(args)
    except _StopAfterMetadata:
      pass
  return SimpleNamespace(
      stored_routing=stored_routing,
      case_needs_the_model=case_needs_the_model,
      server_check=server_check,
      write_metadata=write_metadata,
  )


def test_a_run_with_only_scoring_left_makes_no_connection_to_the_server(
    results_dir, monkeypatch, capsys
):
  stored = _routing()
  _store_result(results_dir, "20260727_000000", _model_name(stored))

  calls = _run_main(monkeypatch, stored=stored, needs_the_model=False)

  calls.server_check.assert_not_called()
  # The run is recorded with the route of its stored results.
  assert calls.write_metadata.call_args.kwargs["vllm_routing"] == stored
  assert (
      "No case of this run has to be run with the model: the vLLM server is"
      " not contacted."
  ) in capsys.readouterr().out


def test_a_run_with_a_case_to_run_asks_the_server(results_dir, monkeypatch):
  stored = _routing()
  _store_result(results_dir, "20260727_000000", _model_name(stored))
  # What the server reports now is recorded, not what it reported before.
  live = {**_routing(), "endpoints": [{"served_models": {"now": {}}}]}

  calls = _run_main(monkeypatch, stored=stored, needs_the_model=True, live=live)

  calls.server_check.assert_called_once()
  assert calls.write_metadata.call_args.kwargs["vllm_routing"] == live


def test_a_run_with_a_case_to_run_stops_when_the_server_is_down(
    results_dir, monkeypatch
):
  stored = _routing()
  _store_result(results_dir, "20260727_000000", _model_name(stored))
  down = SetupInfrastructureError(
      error_kind="endpoint_unavailable",
      phase="vllm_local_preflight",
      detail="not listening",
  )

  with pytest.raises(SetupInfrastructureError):
    _run_main(monkeypatch, stored=stored, needs_the_model=True, live=down)


def test_a_server_of_another_route_does_not_add_to_the_stored_results(
    results_dir, monkeypatch
):
  stored = _routing("b")
  _store_result(results_dir, "20260727_000000", _model_name(stored))

  with pytest.raises(SystemExit) as stopped:
    _run_main(
        monkeypatch, stored=stored, needs_the_model=True, live=_routing("c")
    )

  message = str(stopped.value)
  assert f"holds results of the model {_model_name(stored)}" in message
  assert f"to evaluate {_model_name(_routing('c'))}" in message


def test_a_first_run_asks_the_server_before_anything_else(
    results_dir, monkeypatch
):
  live = _routing()

  calls = _run_main(monkeypatch, stored=None, needs_the_model=True, live=live)

  calls.server_check.assert_called_once()
  calls.case_needs_the_model.assert_not_called()
  assert calls.write_metadata.call_args.kwargs["vllm_routing"] == live


def test_force_runs_every_case_and_asks_the_server(results_dir, monkeypatch):
  stored = _routing()
  _store_result(results_dir, "20260727_000000", _model_name(stored))

  calls = _run_main(
      monkeypatch,
      stored=stored,
      needs_the_model=False,
      live=_routing(),
      force=True,
  )

  # The stored results are deleted by --force, so they decide nothing.
  calls.stored_routing.assert_not_called()
  calls.case_needs_the_model.assert_not_called()
  calls.server_check.assert_called_once()
