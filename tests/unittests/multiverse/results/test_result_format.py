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

"""The format of per-task result files and the times a run records."""

from datetime import datetime
from datetime import timedelta
from datetime import timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pandas as pd
import pytest

from multiverse.execution import evaluation_state
from multiverse.results import csv_report
from multiverse.results.persistence import RESULT_SCHEMA_VERSION
from multiverse.results.persistence import with_result_schema_version
from multiverse.utils.utc_time import utc_now
from multiverse.utils.utc_time import utc_timestamp
from multiverse.verification.result_preparation import prepare_inference_inputs
from multiverse.verification.result_preparation import save_inference_result

REPO_ROOT = Path(__file__).resolve().parents[4]
UTC_TIMESTAMP = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d{1,6})?Z$")

# Fields that results once carried without any reader, and the text copy of
# the trajectory. A result has `trajectory` and nothing derived from it.
RETIRED_FIELDS = (
    "gold_initial",
    "final_assertion_with_inspection",
    "requires_assertion_hard_coding",
    "user_persona",
    "agent_persona",
    "absence_of_action_in_final_assertion",
    "intermediate_states",
    "query_domain",
    "edge_case_category",
    "base",
    "number_of_api_services",
    "sample_category",
    "parsed_logs",
)


def test_version_is_the_first_field_and_cannot_be_overridden():
  stamped = with_result_schema_version({"sample_id": "s", "schema_version": 99})

  assert list(stamped) == ["schema_version", "sample_id"]
  assert stamped["schema_version"] == RESULT_SCHEMA_VERSION == 1


def test_new_results_start_without_the_retired_fields():
  assert not set(RETIRED_FIELDS) & set(evaluation_state.evaluation_data)


def test_a_written_result_states_its_version_and_has_no_retired_field(
    monkeypatch, tmp_path
):
  monkeypatch.setenv("MULTIVERSE_API_VERSION", "v1.1.0")
  # The fields every result starts with, without the values an earlier task
  # of this process may have left in the shared record.
  record = {
      **dict.fromkeys(evaluation_state.evaluation_data),
      "sample_id": "00001_task",
      "trajectory": [
          {"type": "ai", "data": {"content": "done"}},
          {"final_assertion_passed": True, "final_assertion_errors": []},
      ],
  }

  path = save_inference_result(
      "format", "model", record, results_dir=str(tmp_path)
  )

  written = json.loads(Path(path).read_text())
  assert next(iter(written)) == "schema_version"
  assert written["schema_version"] == RESULT_SCHEMA_VERSION
  assert not set(RETIRED_FIELDS) & set(written)
  assert written["final_assertion_verdict"] is True
  assert written["agent_token_usage"] is None
  assert written["user_simulator_token_usage"] is None
  # A scoring output, absent until the case is scored.
  assert "verifier_token_usage" not in written


def test_preparing_a_result_does_not_add_a_text_copy_of_the_trajectory():
  record = {"trajectory": [{"type": "ai", "data": {"content": "final answer"}}]}

  prepare_inference_inputs(record)

  assert sorted(record) == [
      "final_assertion_errors",
      "final_assertion_verdict",
      "setup_errors",
      "trajectory",
  ]


def test_summary_has_no_trajectory_column(tmp_path):
  run_dir = tmp_path / "run"
  run_dir.mkdir(parents=True)
  (run_dir / "00001_task.json").write_text(
      json.dumps({
          "sample_id": "00001_task",
          "model_name": "model",
          "query": "q",
          "trajectory": [{"type": "ai", "data": {"content": "x" * 5000}}],
          "final_assertion_verdict": True,
          "verifier_dblevel_output_text": "Evaluation: CORRECT_CHANGES",
          "termination_reason": "completed",
      })
  )

  summary = csv_report.build_unpublished_summary(str(tmp_path / "run"))

  assert isinstance(summary, pd.DataFrame)
  assert summary["sample_id"].tolist() == ["00001_task"]
  assert "trajectory" not in summary.columns
  assert not [name for name in summary.columns if "logs" in name]


def test_utc_timestamp_format():
  assert UTC_TIMESTAMP.match(utc_timestamp())
  assert utc_now().utcoffset() == timedelta(0)


def test_utc_timestamp_converts_other_zones():
  seoul = timezone(timedelta(hours=9))
  moment = datetime(2026, 11, 28, 9, 15, 2, 123456, tzinfo=seoul)

  assert utc_timestamp(moment) == "2026-11-28T00:15:02.123456Z"
  assert utc_timestamp(moment.replace(microsecond=0)) == "2026-11-28T00:15:02Z"


@pytest.mark.parametrize("zone", ["Asia/Seoul", "America/Los_Angeles"])
def test_run_timestamp_and_times_do_not_follow_the_local_zone(zone):
  """A run started in any time zone names its files by the UTC time."""
  program = (
      "import multiverse.config as c;"
      "from multiverse.utils.utc_time import utc_timestamp;"
      "print(c.RUN_TIMESTAMP); print(utc_timestamp())"
  )
  environment = {**os.environ, "TZ": zone, "PYTHONPATH": str(REPO_ROOT)}
  before = datetime.now(timezone.utc)
  output = subprocess.run(
      [sys.executable, "-c", program],
      env=environment,
      capture_output=True,
      text=True,
      check=True,
  ).stdout.split()
  after = datetime.now(timezone.utc)

  run_ts, stamp = output
  assert re.match(r"^\d{8}_\d{6}_\d{6}-[0-9a-f]{8}$", run_ts)
  named = datetime.strptime(run_ts[:22], "%Y%m%d_%H%M%S_%f").replace(
      tzinfo=timezone.utc
  )
  written = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
  for moment in (named, written):
    assert (
        before - timedelta(seconds=1) <= moment <= after + timedelta(seconds=1)
    )
