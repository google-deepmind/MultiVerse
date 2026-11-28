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

"""Tests for reading finished evaluations into a leaderboard submission."""

import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from multiverse.leaderboard import run_folders
from multiverse.leaderboard import submission_format as fmt
from multiverse.leaderboard import submit
from tests.unittests.multiverse.leaderboard import builders

REFERENCE = builders.REFERENCE
ST_TASKS = builders.task_ids_of("ST")


def build(eval_dirs, **options):
  """Run `build_submission` for the trial model."""
  options = {
      "model_name": builders.MODEL_NAME,
      "model_developer": "Trial Lab",
      "model_access": "open",
      "model_url": builders.MODEL_URL,
      "submitter": "Trial Lab",
      "today": "2026-11-28",
      **options,
  }
  return submit.build_submission(list(eval_dirs), REFERENCE, **options)


def collect(eval_dir, **options):
  """Run `collect_evaluation` on one folder into an empty collection."""
  collected = run_folders.Collected()
  setting = run_folders.collect_evaluation(
      str(eval_dir), REFERENCE, collected, **options
  )
  return setting, collected


def sample_of(setting, position):
  """Return the sample id `write_evaluation` gives the task at a position."""
  return f"{position:05d}_{builders.task_ids_of(setting)[position - 1]}"


def rewrite(eval_dir, setting, position, change, **options):
  """Replace the result file of one case of a written evaluation."""
  task_id = builders.task_ids_of(setting)[position - 1]
  record = builders.result_record(task_id, position)
  change(record)
  return builders.write_result(eval_dir, record, **options)


def only_error(collected):
  """Return the one error of a collection that must hold exactly one."""
  assert len(collected.errors) == 1, collected.errors
  return collected.errors[0]


# ---------------------------------------------------------------------------
# A complete submission.
# ---------------------------------------------------------------------------


def test_four_finished_evaluations_give_a_valid_submission(
    evaluation_folders, tmp_path
):
  document, members, collected = build(evaluation_folders)

  assert collected.errors == []
  assert collected.warnings == []
  assert collected.dropped == {}
  score_path, archive_path = submit.write_submission(
      document, members, str(tmp_path)
  )
  assert fmt.check_submission(document, REFERENCE, require_url=False) == []
  with open(archive_path, "rb") as handle:
    assert fmt.check_archive(document, handle, REFERENCE) == []
  assert json.loads(Path(score_path).read_text(encoding="utf-8")) == document


def test_the_score_file_of_four_finished_evaluations(evaluation_folders):
  document, members, _ = build(evaluation_folders)

  assert document["format"] == "multiverse-leaderboard-submission"
  assert document["schema_version"] == 1
  assert (document["release"], document["split"]) == ("v1.1.0", "validation")
  assert document["entry"] == {
      "id": "trial_model-bare",
      "model": {
          "id": "trial_model",
          "name": "Trial Model",
          "developer": "Trial Lab",
          "access": "open",
          "url": builders.MODEL_URL,
      },
      "harness": "bare",
      "submitter": {"name": "Trial Lab"},
      "submitted_on": "2026-11-28",
  }
  assert document["run"] == {
      "api_version": "v1.1.0",
      "agent": "llm_agent",
      "action_model": "trial_model",
      "resolved_model_name": "trial-model-001",
      "user_simulator_model": REFERENCE["user_simulator_model"],
      "verifier_model": REFERENCE["verifier_model"],
      "verifier_votes": 3,
      "max_model_calls_allowed": 320,
      "model_call_timeout_seconds": [240],
      "action_model_behavior": [
          {"tasks": 400, "settings": builders.MODEL_SETTINGS}
      ],
      "developer_instruction_placement": "system",
      "code": {
          "commits": [builders.COMMIT],
          "dirty": False,
          "changed_paths": None,
      },
      "datasets": {
          setting: REFERENCE["datasets"][setting]["sha256"]
          for setting in fmt.SETTINGS
      },
      "completed_at": builders.SCORED_AT,
      "token_usage": {
          name: 400 * count for name, count in builders.TOKEN_USAGE.items()
      },
  }
  assert list(document["tasks"]) == sorted(REFERENCE["tasks"])
  assert set(members) == set(REFERENCE["tasks"])
  for task_id, task in document["tasks"].items():
    known = REFERENCE["tasks"][task_id]
    assert task["setting"] == known["setting"]
    assert task["passed"] is True
    assert [
        check for check in fmt.CHECKS if task["checks"][check] == "pass"
    ] == known["checks"]
    assert task["trajectory_sha256"] == fmt.sha256_hex(members[task_id])
  assert document["summary"]["Average"] == {"passed": 400, "scored": 400}
  # The archive does not exist yet: `write_submission` describes it.
  assert document["trajectories"] == {"url": None, "sha256": "", "bytes": 0}


def test_a_member_is_the_result_file_without_the_database_states(
    evaluation_folders,
):
  _, members, _ = build(evaluation_folders)
  task_id = ST_TASKS[0]

  member = json.loads(members[task_id])

  assert members[task_id] == fmt.canonical_json(member)
  assert member["task_id"] == task_id
  assert member["setting"] == "ST"
  assert member["sample_id"] == f"00001_{task_id}"
  assert set(member) <= set(fmt.TRAJECTORY_FIELDS)
  assert "initial_db_state" not in member
  assert [message["type"] for message in member["model_logs"]] == [
      "system",
      "human",
      "ai",
      "tool",
      "ai",
  ]
  assert b"gemini_replay" not in members[task_id]
  assert b"signature" not in members[task_id]


def test_the_order_of_the_evaluations_does_not_matter(evaluation_folders):
  document, members, _ = build(evaluation_folders)

  reordered, reordered_members, _ = build(reversed(evaluation_folders))

  assert reordered == document
  assert json.dumps(reordered) == json.dumps(document)
  assert reordered_members == members


def test_collect_evaluation_returns_the_setting_of_the_folder(
    evaluation_folders,
):
  messages = []

  setting, collected = collect(evaluation_folders[1], progress=messages.append)

  assert setting == "IF"
  assert collected.errors == []
  assert set(collected.tasks) == set(builders.task_ids_of("IF"))
  assert collected.datasets == {"IF": REFERENCE["datasets"]["IF"]["sha256"]}
  assert collected.commits == {builders.COMMIT}
  assert collected.dirty is False
  assert collected.completed_at == builders.SCORED_AT
  assert messages == [
      f"trial-IF: read {count} of 100 cases" for count in (25, 50, 75, 100)
  ]


def test_failed_cases_are_scored_cases(tmp_path):
  def fail_some(record):
    position = int(record["sample_id"].split("_")[0])
    if position == 1:
      record["final_assertion_outcome"] = False
    if position == 2:
      builders.set_verdict(record, "dblevel", False)

  folders = builders.write_evaluations(
      tmp_path, per_setting=3, change=fail_some
  )

  document, _, collected = build(folders)

  assert collected.errors == []
  assert document["summary"] == {
      "Average": {"passed": 4, "scored": 12},
      "ST": {"passed": 1, "scored": 3},
      "IF": {"passed": 1, "scored": 3},
      "MT": {"passed": 1, "scored": 3},
      "MTIF": {"passed": 1, "scored": 3},
  }
  first, second, third = (document["tasks"][task] for task in ST_TASKS[:3])
  assert (first["passed"], first["checks"]["final_assertion"]) == (
      False,
      "fail",
  )
  assert (second["passed"], second["checks"]["dblevel"]) == (False, "fail")
  assert third["passed"] is True


def test_a_harness_run_is_an_entry_of_that_harness(tmp_path):
  def under_hermes(record):
    record["agent"] = "harness_agent"
    for identity in (
        "multiverse_inference_identity",
        "multiverse_scoring_identity",
    ):
      record[identity]["agent"] = "harness_agent"
      record[identity]["harness"] = "hermes"

  folders = builders.write_evaluations(
      tmp_path, per_setting=2, change=under_hermes
  )

  document, _, collected = build(folders)

  assert collected.errors == []
  assert document["entry"]["id"] == "trial_model-hermes"
  assert document["entry"]["harness"] == "hermes"
  assert document["run"]["agent"] == "harness_agent"


def test_optional_links_of_the_entry(tmp_path):
  folders = builders.write_evaluations(tmp_path, per_setting=1)

  document, _, _ = build(
      folders,
      model_url="https://example.org/model",
      submitter_url="https://example.org/lab",
  )

  assert document["entry"]["model"]["url"] == "https://example.org/model"
  assert document["entry"]["submitter"] == {
      "name": "Trial Lab",
      "url": "https://example.org/lab",
  }


def test_the_submission_date_defaults_to_today(tmp_path):
  folders = builders.write_evaluations(tmp_path, per_setting=1)

  before = datetime.datetime.now(datetime.timezone.utc).date()
  document, _, _ = build(folders, today=None)
  after = datetime.datetime.now(datetime.timezone.utc).date()

  # The date in UTC, whatever the time zone of this machine.
  assert document["entry"]["submitted_on"] in (
      before.isoformat(),
      after.isoformat(),
  )


def test_a_run_without_a_resolved_model_name_does_not_state_one(tmp_path):
  def unresolved(record):
    record["multiverse_inference_identity"]["resolved_model_name"] = None

  folders = builders.write_evaluations(
      tmp_path, per_setting=1, change=unresolved
  )

  document, _, collected = build(folders)

  assert collected.errors == []
  assert "resolved_model_name" not in document["run"]


def test_token_usage_is_left_out_unless_every_case_reports_it(tmp_path):
  folders = builders.write_evaluations(tmp_path, per_setting=2)
  document, _, _ = build(folders)
  assert document["run"]["token_usage"] == {
      name: 8 * count for name, count in builders.TOKEN_USAGE.items()
  }

  rewrite(folders[0], "ST", 1, lambda record: record.pop("agent_token_usage"))
  document, _, collected = build(folders)

  assert collected.errors == []
  assert "token_usage" not in document["run"]


def test_the_completion_time_is_that_of_the_last_scored_case(tmp_path):
  folders = builders.write_evaluations(tmp_path, per_setting=2)
  rewrite(
      folders[2],
      "MT",
      2,
      lambda record: record.update(scored_at="2026-11-29T08:00:00.000000Z"),
  )

  document, _, _ = build(folders)

  assert document["run"]["completed_at"] == "2026-11-29T08:00:00.000000Z"


# ---------------------------------------------------------------------------
# Evaluations that cannot be submitted.
# ---------------------------------------------------------------------------


def test_a_skipped_case_cannot_be_submitted(tmp_path):
  folders = builders.write_evaluations(tmp_path, per_setting=3)

  def skip(record):
    for field in list(record):
      if field.startswith(("autorater_", "final_assertion")):
        del record[field]
    record.update(
        skipped=True,
        skip_kind="transient_infra",
        skip_reason="The provider returned 429.",
    )

  rewrite(folders[2], "MT", 2, skip)

  document, members, collected = build(folders)

  assert document is None
  assert members == {}
  assert collected.errors == [
      "trial-MT: 1 cases are not scored (skipped, or a check has no verdict);"
      " resume the evaluation until every case is scored (for example"
      f" {sample_of('MT', 2)})"
  ]


def test_a_scored_case_marked_as_skipped_cannot_be_submitted(tmp_path):
  folder = builders.write_evaluation(tmp_path, "ST", task_ids=ST_TASKS[:2])
  rewrite(folder, "ST", 1, lambda record: record.update(skipped=True))

  setting, collected = collect(folder)

  assert setting == "ST"
  assert only_error(collected).startswith("trial-ST: 1 cases are not scored")
  assert set(collected.tasks) == {ST_TASKS[1]}


@pytest.mark.parametrize(
    "change",
    [
        lambda record: record.pop("autorater_dblevel_outcome"),
        lambda record: record["autorater_dimension_status"].update(
            dblevel="error"
        ),
        lambda record: record.update(final_assertion_outcome=None),
        lambda record: record.update(autorater_dblevel_outcome=False),
        lambda record: record.update(autorater_votes=[]),
    ],
)
def test_a_case_without_a_verdict_of_every_check_cannot_be_submitted(
    tmp_path, change
):
  folder = builders.write_evaluation(tmp_path, "ST", task_ids=ST_TASKS[:2])
  rewrite(folder, "ST", 2, change)

  _, collected = collect(folder)

  assert only_error(collected) == (
      "trial-ST: 1 cases are not scored (skipped, or a check has no verdict);"
      " resume the evaluation until every case is scored (for example"
      f" {sample_of('ST', 2)})"
  )


@pytest.mark.parametrize("version", [None, 0, 2])
def test_a_case_without_the_current_schema_version_cannot_be_submitted(
    tmp_path, version
):
  folders = builders.write_evaluations(tmp_path, per_setting=3)

  def older(record):
    if version is None:
      del record["schema_version"]
    else:
      record["schema_version"] = version

  rewrite(folders[1], "IF", 1, older)
  rewrite(folders[1], "IF", 3, older)

  document, _, collected = build(folders)

  assert document is None
  assert collected.errors == [
      "trial-IF: 2 cases were written by a version of the code without"
      " `schema_version`; run them again with the current code (for example"
      f" {sample_of('IF', 1)})"
  ]


def test_two_evaluations_of_the_same_setting_cannot_be_submitted(tmp_path):
  folders = builders.write_evaluations(tmp_path, per_setting=2)
  again = builders.write_evaluation(
      tmp_path, "ST", name="trial-ST-again", task_ids=ST_TASKS[:2]
  )

  document, _, collected = build([*folders, again])

  assert document is None
  assert collected.errors == [
      (
          f"trial-ST-again: {sample_of('ST', 1)}: the task is in two of the"
          " evaluations"
      ),
      (
          f"trial-ST-again: {sample_of('ST', 2)}: the task is in two of the"
          " evaluations"
      ),
      (
          "trial-ST-again: a second evaluation of ST; give one evaluation per"
          " setting"
      ),
  ]


def test_one_setting_split_over_two_evaluations_cannot_be_submitted(tmp_path):
  folders = builders.write_evaluations(tmp_path, per_setting=2)
  rest = builders.write_evaluation(
      tmp_path, "ST", name="trial-ST-rest", task_ids=ST_TASKS[2:4]
  )

  document, _, collected = build([*folders, rest])

  assert document is None
  assert collected.errors == [
      "trial-ST-rest: a second evaluation of ST; give one evaluation per"
      " setting"
  ]


def test_a_missing_setting_cannot_be_submitted(tmp_path):
  folders = builders.write_evaluations(tmp_path, per_setting=2)

  document, _, collected = build(folders[:3])

  assert document is None
  assert collected.errors == [
      "no evaluation of MTIF: a submission needs one finished evaluation of"
      " each of ST, IF, MT, MTIF"
  ]


def test_no_evaluations_cannot_be_submitted():
  document, _, collected = build([])

  assert document is None
  assert only_error(collected).startswith("no evaluation of ST, IF, MT, MTIF")


@pytest.mark.parametrize("dirty", [True, None])
def test_a_dirty_invocation_cannot_be_submitted(tmp_path, dirty):
  folders = builders.write_evaluations(tmp_path, per_setting=2)
  builders.write_metadata(folders[3], [builders.invocation(dirty=dirty)])

  document, _, collected = build(folders)

  assert document is None
  assert collected.errors == [
      "an evaluation ran from code with uncommitted changes (git_dirty);"
      " commit the changes and run again"
  ]


def test_an_invocation_without_a_commit_cannot_be_submitted(tmp_path):
  folders = builders.write_evaluations(tmp_path, per_setting=1)
  builders.write_metadata(folders[0], [builders.invocation(commit=None)])

  document, _, collected = build(folders)

  assert document is None
  assert collected.errors == [
      f"trial-ST: {sample_of('ST', 1)}: its invocation recorded no code commit"
  ]


@pytest.mark.parametrize(
    "identity, field, value, name",
    [
        (
            "multiverse_scoring_identity",
            "verifier_model",
            "gemini_3_flash",
            "verifier_model",
        ),
        (
            "multiverse_inference_identity",
            "user_simulator_model",
            "gemini_3_flash",
            "user_simulator_model",
        ),
        (
            "multiverse_inference_identity",
            "max_model_calls_allowed",
            1000,
            "max_model_calls_allowed",
        ),
        (
            "multiverse_inference_identity",
            "tool_version",
            "v1.0.0",
            "api_version",
        ),
        (
            "multiverse_inference_identity",
            "action_model",
            "trial_model_b",
            "action_model",
        ),
        ("multiverse_inference_identity", "harness", "hermes", "harness"),
    ],
)
def test_cases_that_do_not_share_one_setting_cannot_be_submitted(
    tmp_path, identity, field, value, name
):
  folders = builders.write_evaluations(tmp_path, per_setting=2)
  usual = builders.result_record(ST_TASKS[0])[identity][field]

  def other_setting(record):
    record[identity][field] = value

  # One evaluation was run with another setting than the other three.
  builders.write_evaluation(
      tmp_path,
      "MTIF",
      task_ids=builders.task_ids_of("MTIF")[:2],
      change=other_setting,
  )

  document, _, collected = build(folders)

  found = ", ".join(sorted([json.dumps(usual), json.dumps(value)]))
  assert document is None
  assert collected.errors == [
      f"the cases do not share one {name}: found {found}"
  ]


def test_one_case_scored_by_another_verifier_model_cannot_be_submitted(
    tmp_path,
):
  folders = builders.write_evaluations(tmp_path, per_setting=3)

  def other_verifier(record):
    record["multiverse_scoring_identity"]["verifier_model"] = "gemini_3_flash"
    record["verifier_model"] = "gemini_3_flash"

  rewrite(folders[0], "ST", 2, other_verifier)

  document, _, collected = build(folders)

  assert document is None
  assert collected.errors == [
      "the cases do not share one verifier_model: found"
      ' "gemini_3_1_pro_high", "gemini_3_flash"'
  ]


def test_a_number_of_votes_shared_by_all_cases_is_stated_not_judged(tmp_path):
  def one_vote(record):
    record["multiverse_scoring_identity"]["scoring_semantics"][
        "verifier_votes"
    ] = 1

  folders = builders.write_evaluations(tmp_path, per_setting=1, change=one_vote)

  document, _, collected = build(folders)

  # Reading the folders does not compare with the leaderboard's settings;
  # the check of the score file does.
  assert collected.errors == []
  assert document["run"]["verifier_votes"] == 1
  assert (
      "run.verifier_votes is 1; the leaderboard requires 3"
      in fmt.check_submission(document, REFERENCE, require_url=False)
  )


def other_model_folders(root):
  """Write four evaluations that each hold the results of two models."""
  folders = builders.write_evaluations(root, per_setting=2)

  def of_other_model(record):
    record["final_assertion_outcome"] = False
    record["model_name"] = "other-model"
    for identity in (
        "multiverse_inference_identity",
        "multiverse_scoring_identity",
    ):
      record[identity]["action_model"] = "other_model"
      record[identity]["resolved_model_name"] = "other-model-002"

  builders.write_evaluations(
      root, per_setting=2, model_dir="other-model", change=of_other_model
  )
  return folders


def test_two_model_folders_need_a_choice(tmp_path):
  folders = other_model_folders(tmp_path)

  document, _, collected = build(folders)

  assert document is None
  assert collected.errors == [
      f"trial-{setting}: expected the results of one model, found 2"
      " (other-model, trial-model); select one with --action_model"
      for setting in fmt.SETTINGS
  ]


@pytest.mark.parametrize(
    "action_model, passed, resolved",
    [
        ("trial_model", 8, "trial-model-001"),
        ("other_model", 0, "other-model-002"),
        # The name of the folder also selects it.
        ("other-model", 0, "other-model-002"),
    ],
)
def test_action_model_selects_one_of_two_model_folders(
    tmp_path, action_model, passed, resolved
):
  folders = other_model_folders(tmp_path)

  document, members, collected = build(folders, action_model=action_model)

  assert collected.errors == []
  assert document["summary"]["Average"] == {"passed": passed, "scored": 8}
  assert document["run"]["resolved_model_name"] == resolved
  assert len(members) == 8


def test_an_action_model_that_no_folder_holds(tmp_path):
  folder = builders.write_evaluation(tmp_path, "ST", task_ids=ST_TASKS[:1])

  setting, collected = collect(folder, action_model="another_model")

  assert setting is None
  assert only_error(collected) == (
      "trial-ST: expected the results of one model, found 0 (none); select"
      " one with --action_model"
  )


@pytest.mark.parametrize("newest_passes", [True, False])
def test_the_newest_of_two_result_files_of_a_sample_is_used(
    tmp_path, newest_passes
):
  folders = builders.write_evaluations(tmp_path, per_setting=2)
  task_id = ST_TASKS[0]
  # The same case from an earlier invocation, with the other outcome.
  rewrite(
      folders[0],
      "ST",
      1,
      lambda record: record.update(final_assertion_outcome=not newest_passes),
      run_ts=builders.EARLIER_RUN_TS,
  )
  rewrite(
      folders[0],
      "ST",
      1,
      lambda record: record.update(final_assertion_outcome=newest_passes),
  )
  builders.write_metadata(
      folders[0],
      [
          builders.invocation(builders.EARLIER_RUN_TS, builders.EARLIER_COMMIT),
          builders.invocation(),
      ],
  )
  model_folder = Path(folders[0]) / builders.MODEL_DIR
  assert len(list(model_folder.glob(f"00001_{task_id}.*.json"))) == 2

  document, members, collected = build(folders)

  assert collected.errors == []
  assert document["tasks"][task_id]["passed"] is newest_passes
  assert (
      json.loads(members[task_id])["final_assertion_outcome"] is newest_passes
  )
  # No result of the earlier invocation is part of the submission.
  assert document["run"]["code"]["commits"] == [builders.COMMIT]


def test_the_commits_of_every_invocation_with_a_result_are_listed(tmp_path):
  folders = builders.write_evaluations(tmp_path, per_setting=2)
  # An evaluation that was resumed: one case from each invocation.
  model_folder = Path(folders[1]) / builders.MODEL_DIR
  sample = sample_of("IF", 1)
  (model_folder / f"{sample}.{builders.RUN_TS}.json").rename(
      model_folder / f"{sample}.{builders.EARLIER_RUN_TS}.json"
  )
  builders.write_metadata(
      folders[1],
      [
          builders.invocation(builders.EARLIER_RUN_TS, builders.EARLIER_COMMIT),
          builders.invocation(),
      ],
  )

  document, _, collected = build(folders)

  assert collected.errors == []
  assert collected.warnings == []
  assert document["run"]["code"]["commits"] == sorted(
      [builders.COMMIT, builders.EARLIER_COMMIT]
  )


def test_an_earlier_dirty_invocation_with_a_result_in_use_is_dirty(tmp_path):
  folders = builders.write_evaluations(tmp_path, per_setting=2)
  model_folder = Path(folders[1]) / builders.MODEL_DIR
  sample = sample_of("IF", 1)
  (model_folder / f"{sample}.{builders.RUN_TS}.json").rename(
      model_folder / f"{sample}.{builders.EARLIER_RUN_TS}.json"
  )
  builders.write_metadata(
      folders[1],
      [
          builders.invocation(builders.EARLIER_RUN_TS, dirty=True),
          builders.invocation(),
      ],
  )

  document, _, collected = build(folders)

  assert document is None
  assert only_error(collected).startswith(
      "an evaluation ran from code with uncommitted changes"
  )


def test_a_result_of_an_invocation_the_metadata_does_not_list_is_refused(
    tmp_path,
):
  # Without its invocation, the code that produced a case is unknown.
  folders = builders.write_evaluations(tmp_path, per_setting=2)
  model_folder = Path(folders[0]) / builders.MODEL_DIR
  sample = sample_of("ST", 2)
  (model_folder / f"{sample}.{builders.RUN_TS}.json").rename(
      model_folder / f"{sample}.{builders.EARLIER_RUN_TS}.json"
  )

  document, _, collected = build(folders)

  assert document is None
  assert collected.errors == [
      f"trial-ST: {sample}: written by an invocation"
      f" ({builders.EARLIER_RUN_TS}) that the evaluation's run metadata does"
      " not list"
  ]


def test_an_invocation_is_also_read_from_its_own_snapshot(tmp_path):
  # An invocation missing from the index is found in the file it wrote.
  folders = builders.write_evaluations(tmp_path, per_setting=2)
  model_folder = Path(folders[0]) / builders.MODEL_DIR
  sample = sample_of("ST", 2)
  (model_folder / f"{sample}.{builders.RUN_TS}.json").rename(
      model_folder / f"{sample}.{builders.EARLIER_RUN_TS}.json"
  )
  snapshot = Path(folders[0]) / f"run_metadata.{builders.EARLIER_RUN_TS}.json"
  snapshot.write_text(
      json.dumps({"git_commit": "b" * 40, "git_dirty": False}),
      encoding="utf-8",
  )

  document, _, collected = build(folders)

  assert collected.errors == []
  assert "b" * 40 in document["run"]["code"]["commits"]


def write_outcome_report(eval_dir, run_ts=builders.RUN_TS, digests=None):
  """Write the outcome report of an invocation over the files in the folder.

  `digests` replaces the recorded sha256 of the named result files.
  """
  declared = []
  for path in sorted((Path(eval_dir) / builders.MODEL_DIR).glob("*.json")):
    identifier = f"{builders.MODEL_DIR}/{path.name}"
    declared.append({
        "schema_version": 1,
        "sample_id": path.name.split(".")[0],
        "model_dir": builders.MODEL_DIR,
        "result_artifact": {
            "identifier": identifier,
            "sha256": (
                (digests or {}).get(
                    identifier, fmt.sha256_hex(path.read_bytes())
                )
            ),
        },
    })
  report = {"schema_version": 1, "run_ts": run_ts, "declared_cases": declared}
  path = Path(eval_dir) / f"outcome_report.{run_ts}.json"
  path.write_text(json.dumps(report), encoding="utf-8")
  return path


def test_result_files_as_their_outcome_report_recorded_them_are_accepted(
    tmp_path,
):
  folders = builders.write_evaluations(tmp_path, per_setting=3)
  for folder in folders:
    write_outcome_report(folder)

  document, _, collected = build(folders)

  assert collected.errors == []
  assert len(document["tasks"]) == 12


def test_a_result_file_changed_after_its_outcome_report_cannot_be_submitted(
    tmp_path,
):
  folders = builders.write_evaluations(tmp_path, per_setting=3)
  # The case failed when the evaluation finished...
  rewrite(
      folders[0],
      "ST",
      2,
      lambda record: record.update(final_assertion_outcome=False),
  )
  write_outcome_report(folders[0])
  # ...and its file says it passed now.
  rewrite(folders[0], "ST", 2, lambda record: None)

  document, _, collected = build(folders)

  assert document is None
  assert collected.errors == [
      "trial-ST: 1 cases differ from the files their outcome report recorded"
      f" (for example {sample_of('ST', 2)})"
  ]


def test_the_newest_outcome_report_of_a_result_file_decides(tmp_path):
  folder = builders.write_evaluation(tmp_path, "ST", task_ids=ST_TASKS[:2])
  name = f"{builders.MODEL_DIR}/{sample_of('ST', 1)}.{builders.RUN_TS}.json"
  later = "20261129_080000_000000-0badc0de"
  write_outcome_report(folder, builders.EARLIER_RUN_TS, {name: "0" * 64})
  write_outcome_report(folder, later)

  _, collected = collect(folder)
  assert collected.errors == []

  write_outcome_report(folder, later, {name: "0" * 64})
  write_outcome_report(folder, builders.EARLIER_RUN_TS)

  _, collected = collect(folder)
  assert only_error(collected).startswith(
      "trial-ST: 1 cases differ from the files their outcome report recorded"
  )


def test_an_outcome_report_that_cannot_be_read_is_ignored(tmp_path):
  folder = builders.write_evaluation(tmp_path, "ST", task_ids=ST_TASKS[:2])
  (Path(folder) / "outcome_report.20261128_120000.json").write_text("{")

  _, collected = collect(folder)

  assert collected.errors == []
  assert len(collected.tasks) == 2


def test_cases_an_outcome_report_does_not_describe_are_not_compared(tmp_path):
  folder = builders.write_evaluation(tmp_path, "ST", task_ids=ST_TASKS[:2])
  report = {
      "run_ts": builders.RUN_TS,
      "declared_cases": [
          "not a case",
          {"sample_id": sample_of("ST", 1)},
          {"result_artifact": {"identifier": 7, "sha256": None}},
      ],
  }
  (Path(folder) / f"outcome_report.{builders.RUN_TS}.json").write_text(
      json.dumps(report)
  )

  _, collected = collect(folder)

  assert collected.errors == []
  assert len(collected.tasks) == 2


def test_a_subfolder_without_result_files_is_not_a_model_folder(tmp_path):
  folder = builders.write_evaluation(tmp_path, "ST", task_ids=ST_TASKS[:2])
  (Path(folder) / "logs").mkdir()
  (Path(folder) / "logs" / "worker.log").write_text("started\n")
  (Path(folder) / "result_summary.csv").write_text("task\n")

  setting, collected = collect(folder)

  assert setting == "ST"
  assert collected.errors == []


def test_a_model_folder_whose_result_cannot_be_read_is_not_selected(tmp_path):
  folder = builders.write_evaluation(tmp_path, "ST", task_ids=ST_TASKS[:1])
  broken = Path(folder) / "broken-model"
  broken.mkdir()
  (broken / f"{sample_of('ST', 1)}.{builders.RUN_TS}.json").write_text("{")

  # By the model of its results the folder cannot be told; by name it can.
  setting, collected = collect(folder, action_model=builders.ACTION_MODEL)
  assert setting == "ST"
  assert collected.errors == []

  setting, collected = collect(folder, action_model="broken-model")
  assert setting is None
  assert collected.errors == [
      "trial-ST: 1 cases cannot be read as result files (for example"
      f" {sample_of('ST', 1)})"
  ]


SENSITIVE = {"the home directory of this machine": b"/home/trial"}


def test_a_trajectory_with_a_sensitive_string_cannot_be_submitted(tmp_path):
  folder = builders.write_evaluation(tmp_path, "ST", task_ids=ST_TASKS[:3])

  def leak(record):
    record["model_logs"][3]["data"][
        "content"
    ] = "FileNotFoundError: /home/trial/notes/plan.txt"

  rewrite(folder, "ST", 2, leak)

  _, collected = collect(folder, sensitive=SENSITIVE)

  assert collected.errors == [
      f"trial-ST: {sample_of('ST', 2)}: the trajectory contains the home"
      " directory of this machine"
  ]
  assert collect(folder)[1].errors == []


def test_a_sensitive_string_that_the_archive_leaves_out_is_no_problem(tmp_path):
  folder = builders.write_evaluation(tmp_path, "ST", task_ids=ST_TASKS[:2])

  def outside_the_archive(record):
    record["initial_db_state"] = {"files": {"path": "/home/trial/data.db"}}
    record["model_logs"][2]["data"]["gemini_replay"] = "/home/trial/replay"
    record["model_logs"][-1]["cwd"] = "/home/trial"

  rewrite(folder, "ST", 1, outside_the_archive)

  _, collected = collect(folder, sensitive=SENSITIVE)

  assert collected.errors == []


def test_build_submission_looks_for_the_sensitive_strings_of_this_machine(
    tmp_path, monkeypatch
):
  folders = builders.write_evaluations(tmp_path, per_setting=2)
  key = "sk-trial-0123456789abcdef"
  rewrite(
      folders[3],
      "MTIF",
      1,
      lambda record: record.update(final_response_text=f"I used {key}."),
  )
  monkeypatch.setattr(
      run_folders,
      "sensitive_strings",
      lambda: {"the value of the environment variable TRIAL_KEY": key.encode()},
  )

  document, members, collected = build(folders)

  assert document is None
  assert members == {}
  assert collected.errors == [
      f"trial-MTIF: {sample_of('MTIF', 1)}: the trajectory contains the value"
      " of the environment variable TRIAL_KEY"
  ]


@pytest.mark.parametrize(
    "option", ["model_developer", "submitter", "model_name", "model_url"]
)
def test_a_score_file_with_a_sensitive_string_cannot_be_submitted(
    tmp_path, monkeypatch, option
):
  folders = builders.write_evaluations(tmp_path, per_setting=2)
  key = "sk-trial-0123456789abcdef"
  monkeypatch.setattr(
      run_folders,
      "sensitive_strings",
      lambda: {"the value of the environment variable TRIAL_KEY": key.encode()},
  )
  assert build(folders)[0] is not None

  # No trajectory holds the string; a field of the entry does.
  document, members, collected = build(
      folders, **{option: f"https://example.org/{key}"}
  )

  assert document is None
  assert members == {}
  assert collected.errors == [
      "the score file would contain the value of the environment variable"
      " TRIAL_KEY"
  ]


def test_sensitive_strings_are_the_home_directory_and_credentials(monkeypatch):
  monkeypatch.setenv("HOME", "/home/trial-user")
  monkeypatch.setenv("TRIAL_API_KEY", "sk-trial-0123456789abcdef")
  monkeypatch.setenv("TRIAL_ACCESS_TOKEN", "token-0123456789abcdef")
  monkeypatch.setenv("trial_password", "correct horse battery staple")
  monkeypatch.setenv("TRIAL_SHORT_KEY", "abc")
  monkeypatch.setenv("TRIAL_REGION", "a region with a long name")

  found = run_folders.sensitive_strings()

  assert found["the home directory of this machine"] == b"/home/trial-user"
  for name, value in (
      ("TRIAL_API_KEY", b"sk-trial-0123456789abcdef"),
      ("TRIAL_ACCESS_TOKEN", b"token-0123456789abcdef"),
      ("trial_password", b"correct horse battery staple"),
  ):
    assert found[f"the value of the environment variable {name}"] == value
  assert not any("TRIAL_SHORT_KEY" in what for what in found)
  assert not any("TRIAL_REGION" in what for what in found)


def test_a_folder_without_run_metadata_is_not_an_evaluation(tmp_path):
  folder = builders.write_evaluation(tmp_path, "ST", task_ids=ST_TASKS[:2])
  os.remove(os.path.join(folder, "run_metadata.json"))

  setting, collected = collect(folder)

  assert setting is None
  assert collected.errors == [
      "trial-ST: no readable run_metadata.json; is this an evaluation folder?"
  ]
  assert collect(tmp_path / "missing")[1].errors == [
      "missing: no readable run_metadata.json; is this an evaluation folder?"
  ]


def test_a_task_setting_in_a_group_is_named_with_its_group(
    tmp_path, monkeypatch
):
  """The lines about a run name it as `multiverse eval` did. A bare `ST`
  would not tell the settings of two groups apart."""
  results = tmp_path / "output" / "results"
  monkeypatch.setattr(run_folders.config, "RESULTS_DIR", results)
  messages = []

  def label_of(folder):
    """The name under which a problem of a folder is reported."""
    builders.write_metadata(folder, [builders.invocation()])
    return only_error(collect(folder)[1]).split(":")[0]

  # Under the results directory: the path of the folder there.
  assert label_of(results / "my-model" / "ST") == "my-model/ST"
  assert label_of(results / "my-model-ST") == "my-model-ST"
  assert label_of(results / "my-model" / "debug") == "my-model/debug"
  # Elsewhere: the folder, with its group when it is a task setting.
  assert label_of(tmp_path / "copies" / "my-model" / "MTIF") == "my-model/MTIF"
  assert label_of(tmp_path / "copies" / "other-model" / "MTIF") == (
      "other-model/MTIF"
  )
  assert label_of(tmp_path / "copies" / "trial-ST") == "trial-ST"

  folder = builders.write_evaluation(results, "IF", name="my-model/IF")
  setting, collected = collect(folder, progress=messages.append)

  assert setting == "IF"
  assert collected.errors == []
  assert messages == [
      f"my-model/IF: read {count} of 100 cases" for count in (25, 50, 75, 100)
  ]


def test_a_folder_without_results_is_reported(tmp_path):
  builders.write_metadata(tmp_path / "trial-ST", [builders.invocation()])

  setting, collected = collect(tmp_path / "trial-ST")

  assert setting is None
  assert only_error(collected).startswith(
      "trial-ST: expected the results of one model, found 0 (none)"
  )


def test_a_result_file_that_cannot_be_read_is_reported(tmp_path):
  folder = builders.write_evaluation(tmp_path, "ST", task_ids=ST_TASKS[:3])
  model_folder = Path(folder) / builders.MODEL_DIR
  (model_folder / f"{sample_of('ST', 1)}.{builders.RUN_TS}.json").write_text(
      '{"schema_version": 1, "sample_id"'
  )
  (model_folder / f"{sample_of('ST', 3)}.{builders.RUN_TS}.json").write_text(
      "[]"
  )

  setting, collected = collect(folder)

  assert setting == "ST"
  assert collected.errors == [
      "trial-ST: 2 cases cannot be read as result files (for example"
      f" {sample_of('ST', 1)})"
  ]


def test_a_file_that_is_not_a_sample_of_the_dataset_is_reported(tmp_path):
  folder = builders.write_evaluation(tmp_path, "ST", task_ids=ST_TASKS[:1])
  (Path(folder) / builders.MODEL_DIR / "notes.json").write_text("{}")

  _, collected = collect(folder)

  assert collected.errors == ["trial-ST: notes: not a sample of the dataset"]


def test_results_of_a_task_file_that_is_not_released_are_reported(tmp_path):
  def other_task_file(record):
    record["multiverse_inference_identity"]["dataset_sha256"] = "0" * 64

  folder = builders.write_evaluation(
      tmp_path, "ST", task_ids=ST_TASKS[:12], change=other_task_file
  )

  setting, collected = collect(folder)

  assert setting is None
  assert len(collected.errors) == 11
  assert collected.errors[0] == (
      f"trial-ST: {sample_of('ST', 1)}: the task file of the run is not a"
      " released file of v1.1.0"
  )
  assert collected.errors[-1] == "trial-ST: ... and 2 more problems"
  assert collected.tasks == {}


def test_a_case_of_another_setting_in_the_folder_is_reported(tmp_path):
  folder = builders.write_evaluation(tmp_path, "ST", task_ids=ST_TASKS[:2])
  stray = builders.result_record(builders.task_ids_of("IF")[0], 3)
  builders.write_result(folder, stray)

  setting, collected = collect(folder)

  assert setting == "ST"
  assert collected.errors == [
      f"trial-ST: {stray['sample_id']}: belongs to IF, not ST"
  ]
  assert set(collected.tasks) == set(ST_TASKS[:2])


def test_message_parts_left_out_of_the_archive_are_counted(tmp_path):
  def with_unknown_parts(record):
    record["model_logs"].insert(2, {"type": "harness_event", "data": {}})
    record["model_logs"][3]["data"]["content"].append({"type": "image"})

  folders = builders.write_evaluations(
      tmp_path, per_setting=2, change=with_unknown_parts
  )

  _, members, collected = build(folders)

  assert collected.errors == []
  assert collected.dropped == {
      "message of type 'harness_event'": 8,
      "content block of type 'image'": 8,
  }
  assert not any(b"harness_event" in member for member in members.values())


def test_an_incomplete_evaluation_is_found_by_the_check_of_the_score_file(
    tmp_path,
):
  folders = builders.write_evaluations(tmp_path, per_setting=2)

  document, members, collected = build(folders)
  submit.write_submission(document, members, str(tmp_path / "out"))

  assert collected.errors == []
  assert fmt.check_submission(document, REFERENCE, require_url=False) == [
      "392 validation tasks have no result, for example"
      f" {sorted(set(REFERENCE['tasks']) - set(document['tasks']))[0]}"
  ]


def test_a_result_file_with_an_unpaired_surrogate_is_archived(tmp_path):
  folders = builders.write_evaluations(tmp_path, per_setting=1)
  # What a model call cut off in the middle of an emoji leaves in a result.
  cut_off = json.loads('"Done \\ud83d"')
  path = rewrite(
      folders[0],
      "ST",
      1,
      lambda record: record.update(final_response_text=cut_off),
  )
  assert "\\ud83d" in path.read_text(encoding="utf-8")

  document, members, collected = build(folders)

  # The archive member is ASCII, so the text keeps its escape and reads back.
  assert collected.errors == []
  member = members[fmt.task_id_of(sample_of("ST", 1))]
  assert b"Done \\ud83d" in member
  assert json.loads(member)["final_response_text"] == cut_off


# ---------------------------------------------------------------------------
# The difference between the code of the run and the public code.
# ---------------------------------------------------------------------------


def test_changed_paths_of_the_commits_are_part_of_the_score_file(
    tmp_path, monkeypatch
):
  folders = builders.write_evaluations(tmp_path, per_setting=1)
  asked = []

  def changed_paths(repository, commits):
    asked.append((repository, commits))
    return ["multiverse/model_registry/configs/trial_model.yaml"]

  monkeypatch.setattr(run_folders, "changed_paths", changed_paths)

  document, _, _ = build(folders, repository="/checkout")

  assert asked == [("/checkout", [builders.COMMIT])]
  assert document["run"]["code"]["changed_paths"] == [
      "multiverse/model_registry/configs/trial_model.yaml"
  ]


def test_a_model_file_that_no_commit_holds_is_among_the_changed_paths(
    tmp_path, monkeypatch
):
  folders = builders.write_evaluations(tmp_path, per_setting=1)
  model_file = "multiverse/model_registry/configs/my-model.json"
  # Two evaluations ran with the new file (one names it twice); the others
  # recorded none, or could not read the state of the checkout.
  for folder, recorded in zip(
      folders, ([model_file], [model_file] * 2, [], None)
  ):
    builders.write_metadata(
        folder, [{**builders.invocation(), "git_new_model_files": recorded}]
    )
  monkeypatch.setattr(run_folders, "changed_paths", lambda *_: ["README.md"])

  document, _, collected = build(folders, repository="/checkout")

  assert collected.errors == []
  assert document["run"]["code"]["dirty"] is False
  assert document["run"]["code"]["changed_paths"] == ["README.md", model_file]


def test_a_new_model_file_does_not_stand_in_for_unknown_changed_paths(
    tmp_path, monkeypatch
):
  folders = builders.write_evaluations(tmp_path, per_setting=1)
  builders.write_metadata(
      folders[0],
      [{
          **builders.invocation(),
          "git_new_model_files": [
              "multiverse/model_registry/configs/my-model.json"
          ],
      }],
  )
  # This checkout does not have the commit of the run.
  monkeypatch.setattr(run_folders, "changed_paths", lambda *_: None)

  document, _, _ = build(folders, repository="/checkout")

  assert document["run"]["code"]["changed_paths"] is None


def test_without_a_checkout_the_changed_paths_are_unknown(
    tmp_path, monkeypatch
):
  folders = builders.write_evaluations(tmp_path, per_setting=1)
  monkeypatch.setattr(
      run_folders, "changed_paths", lambda *_: pytest.fail("not to be asked")
  )

  document, _, _ = build(folders)

  assert document["run"]["code"]["changed_paths"] is None


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_changed_paths_lists_what_differs_from_the_public_code(tmp_path):
  def git(*arguments):
    completed = subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=Trial",
            "-c",
            "user.email=trial@example.org",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "core.hooksPath=/dev/null",
            *arguments,
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()

  git("init", "--quiet")
  (tmp_path / "agent.py").write_text("public = 1\n")
  (tmp_path / "README.md").write_text("Public.\n")
  git("add", ".")
  git("commit", "--quiet", "-m", "Public code")
  public = git("rev-parse", "HEAD")
  git("update-ref", "refs/remotes/origin/main", public)
  (tmp_path / "agent.py").write_text("public = 2\n")
  (tmp_path / "configs").mkdir()
  (tmp_path / "configs" / "trial_model.yaml").write_text("name: trial\n")
  git("add", ".")
  git("commit", "--quiet", "-m", "Add the trial model")
  first = git("rev-parse", "HEAD")
  (tmp_path / "README.md").write_text("Changed.\n")
  git("add", ".")
  git("commit", "--quiet", "-m", "Change the README")
  second = git("rev-parse", "HEAD")
  repository = str(tmp_path)

  assert run_folders.changed_paths(repository, [public]) == []
  assert run_folders.changed_paths(repository, [first]) == [
      "agent.py",
      "configs/trial_model.yaml",
  ]
  assert run_folders.changed_paths(repository, [first, second]) == [
      "README.md",
      "agent.py",
      "configs/trial_model.yaml",
  ]
  # A commit this checkout does not have, and a folder that is no checkout.
  assert run_folders.changed_paths(repository, [first, "0" * 40]) is None
  assert (
      run_folders.changed_paths(str(tmp_path / "configs" / "x"), [first])
      is None
  )
  assert (
      run_folders.changed_paths(repository, [first], upstream="origin/gone")
      is None
  )


# ---------------------------------------------------------------------------
# The entry is checked before any result file is read.
# ---------------------------------------------------------------------------


def test_a_model_name_without_ascii_letters_needs_a_model_id(tmp_path):
  folders = builders.write_evaluations(tmp_path, per_setting=1)

  document, members, collected = build(folders, model_name="通义千问")

  assert (document, members) == (None, {})
  assert only_error(collected) == (
      "the model needs an identifier of lowercase letters, digits and"
      " underscores; '' is none. Pass one with --model_id"
  )
  # No result file was read.
  assert collected.tasks == {} and collected.settings == {}


def test_a_given_model_id_names_the_entry(evaluation_folders, monkeypatch):
  monkeypatch.setattr(run_folders, "changed_paths", lambda *_: [])

  document, _, collected = build(
      evaluation_folders, model_name="通义千问", model_id="tongyi_qianwen"
  )

  assert collected.errors == []
  assert document["entry"]["id"] == "tongyi_qianwen-bare"
  assert document["entry"]["model"]["id"] == "tongyi_qianwen"
  assert document["entry"]["model"]["name"] == "通义千问"


def test_an_entry_that_the_leaderboard_would_refuse_stops_before_reading():
  document, _, collected = build(
      ["/no/such/folder"], model_developer="Lab <b>", submitter_url="ftp://x"
  )

  assert document is None
  assert collected.errors == [
      "entry.model.developer must be 1 to 60 printable characters",
      "entry.submitter.url must be an https address",
  ]


def test_a_long_list_of_changed_paths_ends_with_the_count_of_the_rest(
    evaluation_folders, monkeypatch
):
  paths = [f"multiverse/module_{at:04d}.py" for at in range(620)]
  monkeypatch.setattr(run_folders, "changed_paths", lambda *_: paths)

  document, _, collected = build(evaluation_folders, repository="/repository")

  assert collected.errors == []
  changed = document["run"]["code"]["changed_paths"]
  assert len(changed) == fmt.MAX_CHANGED_PATHS
  assert changed[:-1] == paths[: fmt.MAX_CHANGED_PATHS - 1]
  assert changed[-1] == f"({620 - (fmt.MAX_CHANGED_PATHS - 1)} more paths)"


def test_a_sensitive_string_is_found_as_json_writes_it(tmp_path):
  # A backslash, a quote and a character outside ASCII are escapes in the
  # archive, so the string is searched in that form.
  secret = 'C:\\Users\\ana "é"'
  assert run_folders.as_json_text(secret) == b'C:\\\\Users\\\\ana \\"\\u00e9\\"'
  folders = builders.write_evaluations(tmp_path, per_setting=1)
  rewrite(
      folders[0],
      "ST",
      1,
      lambda record: record.update(final_response_text=f"See {secret}."),
  )

  _, collected = collect(
      folders[0], sensitive={"a secret": run_folders.as_json_text(secret)}
  )

  assert only_error(collected) == (
      f"trial-ST: {sample_of('ST', 1)}: the trajectory contains a secret"
  )


# ---------------------------------------------------------------------------
# The limit on one model request that the cases ran under.
# ---------------------------------------------------------------------------


def test_the_limits_on_a_model_request_are_listed_in_ascending_order(
    tmp_path, monkeypatch
):
  # One case was run again under a longer limit; the other files state none
  # and so ran under the default.
  monkeypatch.setattr(run_folders, "changed_paths", lambda *_: [])
  folders = builders.write_evaluations(tmp_path)
  rewrite(
      folders[0],
      "ST",
      1,
      lambda record: record.update(model_call_timeout_seconds=1500),
  )

  document, members, collected = build(folders)

  assert collected.errors == []
  assert document["run"]["model_call_timeout_seconds"] == [240, 1500]
  member = json.loads(members[fmt.task_id_of(sample_of("ST", 1))])
  assert member["model_call_timeout_seconds"] == 1500


@pytest.mark.parametrize("stated", [0, 3601, 240.0, "240", True])
def test_a_stated_limit_that_is_no_limit_is_refused(tmp_path, stated):
  folders = builders.write_evaluations(tmp_path, per_setting=1)
  rewrite(
      folders[0],
      "ST",
      1,
      lambda record: record.update(model_call_timeout_seconds=stated),
  )

  _, collected = collect(folders[0])

  assert only_error(collected) == (
      f"trial-ST: {sample_of('ST', 1)}: model_call_timeout_seconds is not a"
      " limit on a model request"
  )


# ---------------------------------------------------------------------------
# The attempts of a task: how often it reached a score, how often it was
# skipped.
# ---------------------------------------------------------------------------

LATER_RUN_TS = "20261129_150000_000000-0badc0de"


def another_run(record):
  """Give a result the trajectory of another run of the same task."""
  record["model_logs"] = [
      *record["model_logs"],
      {"type": "ai", "data": {"content": "Another run."}},
  ]


def skip_record(record):
  """Make a result the record of a skipped case, which holds no trajectory."""
  record.update(skipped=True, skip_kind="transient_infra")
  del record["model_logs"]


def write_attempt_report(eval_dir, run_ts, cases, modes=None, model_dir=None):
  """Write the outcome report of one invocation.

  `cases` are the (sample id, category) pairs the invocation attempted, and
  `modes` gives the execution mode of a sample where the report states one.
  """
  model_dir = model_dir or builders.MODEL_DIR
  report = {
      "schema_version": 3,
      "run_ts": run_ts,
      "cases": [
          {"sample_id": sample, "model_dir": model_dir, "category": category}
          for sample, category in cases
      ],
      "declared_cases": [
          {"sample_id": sample, "model_dir": model_dir, "execution_mode": mode}
          for sample, mode in (modes or {}).items()
      ],
  }
  path = Path(eval_dir) / f"outcome_report.{run_ts}.json"
  path.write_text(json.dumps(report), encoding="utf-8")


def attempts_of(folders, position=1):
  document, _, collected = build(folders)
  assert collected.errors == []
  return document["tasks"][ST_TASKS[position - 1]]["attempts"]


def two_invocations(eval_dir):
  builders.write_metadata(
      eval_dir,
      [
          builders.invocation(builders.EARLIER_RUN_TS, builders.EARLIER_COMMIT),
          builders.invocation(),
      ],
  )


def test_a_task_that_was_run_once_has_one_scored_attempt(tmp_path):
  folders = builders.write_evaluations(tmp_path, per_setting=2)

  assert attempts_of(folders) == {"scored": 1, "skipped": 0}
  assert attempts_of(folders, position=2) == {"scored": 1, "skipped": 0}


def test_a_retry_after_an_infrastructure_failure_is_a_skipped_attempt(
    tmp_path,
):
  folders = builders.write_evaluations(tmp_path, per_setting=2)
  rewrite(folders[0], "ST", 1, skip_record, run_ts=builders.EARLIER_RUN_TS)
  two_invocations(folders[0])

  assert attempts_of(folders) == {"scored": 1, "skipped": 1}
  assert attempts_of(folders, position=2) == {"scored": 1, "skipped": 0}


def test_a_task_run_again_after_a_scored_result_has_two_scored_attempts(
    tmp_path,
):
  folders = builders.write_evaluations(tmp_path, per_setting=2)
  rewrite(folders[0], "ST", 1, another_run, run_ts=builders.EARLIER_RUN_TS)
  two_invocations(folders[0])

  assert attempts_of(folders) == {"scored": 2, "skipped": 0}


def test_a_trajectory_that_was_scored_twice_is_one_attempt(tmp_path):
  # `--force_score` copies a result to a new file and scores it again.
  folders = builders.write_evaluations(tmp_path, per_setting=2)
  rewrite(
      folders[0],
      "ST",
      1,
      lambda record: record.update(final_assertion_outcome=False),
      run_ts=builders.EARLIER_RUN_TS,
  )
  two_invocations(folders[0])

  assert attempts_of(folders) == {"scored": 1, "skipped": 0}


def test_an_attempt_whose_file_is_gone_is_counted_from_its_report(tmp_path):
  # `--force` deletes the earlier result files of a case; the outcome reports
  # of the earlier invocations still say what happened to it.
  folders = builders.write_evaluations(tmp_path, per_setting=2)
  sample = sample_of("ST", 1)
  write_attempt_report(
      folders[0],
      builders.EARLIER_RUN_TS,
      [(sample, "ordinary_model_outcome")],
      modes={sample: "fresh_inference"},
  )
  write_attempt_report(
      folders[0],
      "20261126_090000_000000-0badc0de",
      [(sample, "transient_infra")],
  )
  # The report of the invocation that wrote the submitted file adds nothing.
  write_attempt_report(
      folders[0],
      builders.RUN_TS,
      [
          (sample, "ordinary_model_outcome"),
          (sample_of("ST", 2), "ordinary_model_outcome"),
      ],
  )

  assert attempts_of(folders) == {"scored": 2, "skipped": 1}
  assert attempts_of(folders, position=2) == {"scored": 1, "skipped": 0}


@pytest.mark.parametrize(
    "mode",
    ["historical_assertion_recheck", "score_only_reused", "fully_resumed"],
)
def test_an_invocation_that_did_not_run_the_model_made_no_attempt(
    tmp_path, mode
):
  folders = builders.write_evaluations(tmp_path, per_setting=1)
  sample = sample_of("ST", 1)
  write_attempt_report(
      folders[0],
      LATER_RUN_TS,
      [(sample, "ordinary_model_outcome")],
      modes={sample: mode},
  )

  assert attempts_of(folders) == {"scored": 1, "skipped": 0}


def test_the_reports_of_another_model_do_not_count(tmp_path):
  folders = builders.write_evaluations(tmp_path, per_setting=1)
  write_attempt_report(
      folders[0],
      builders.EARLIER_RUN_TS,
      [(sample_of("ST", 1), "ordinary_model_outcome")],
      model_dir="another-model",
  )

  assert attempts_of(folders) == {"scored": 1, "skipped": 0}


def test_an_unreadable_earlier_file_counts_as_a_skipped_attempt(tmp_path):
  folders = builders.write_evaluations(tmp_path, per_setting=1)
  earlier = rewrite(
      folders[0], "ST", 1, another_run, run_ts=builders.EARLIER_RUN_TS
  )
  earlier.write_text("{", encoding="utf-8")
  two_invocations(folders[0])

  assert attempts_of(folders) == {"scored": 1, "skipped": 1}


@pytest.mark.parametrize("category", ["unresolved", "worker_failed", None])
def test_a_case_that_an_invocation_did_not_bring_to_an_end_is_no_attempt(
    tmp_path, category
):
  # An invocation that stops early lists the cases it never started, or never
  # finished, as unresolved. They left no result and are not counted.
  folders = builders.write_evaluations(tmp_path, per_setting=1)
  write_attempt_report(
      folders[0], builders.EARLIER_RUN_TS, [(sample_of("ST", 1), category)]
  )

  assert attempts_of(folders) == {"scored": 1, "skipped": 0}


@pytest.mark.parametrize(
    "category", ["transient_infra", "setup_infra", "security_invalid"]
)
def test_every_kind_of_skip_in_a_report_is_a_skipped_attempt(
    tmp_path, category
):
  folders = builders.write_evaluations(tmp_path, per_setting=1)
  write_attempt_report(
      folders[0], builders.EARLIER_RUN_TS, [(sample_of("ST", 1), category)]
  )

  assert attempts_of(folders) == {"scored": 1, "skipped": 1}


def without_scores(record):
  """Leave the trajectory of a result and take its scores away."""
  record["final_assertion_outcome"] = None


def test_a_trajectory_that_was_scored_by_a_later_invocation_is_one_attempt(
    tmp_path,
):
  # An invocation stopped after the model had run; a resume scored the stored
  # trajectory and wrote it again.
  folders = builders.write_evaluations(tmp_path, per_setting=1)
  rewrite(folders[0], "ST", 1, without_scores, run_ts=builders.EARLIER_RUN_TS)
  two_invocations(folders[0])

  assert attempts_of(folders) == {"scored": 1, "skipped": 0}


def test_a_run_that_never_got_a_score_is_a_skipped_attempt(tmp_path):
  folders = builders.write_evaluations(tmp_path, per_setting=1)

  def another_run_without_scores(record):
    another_run(record)
    without_scores(record)

  rewrite(
      folders[0],
      "ST",
      1,
      another_run_without_scores,
      run_ts=builders.EARLIER_RUN_TS,
  )
  two_invocations(folders[0])

  assert attempts_of(folders) == {"scored": 1, "skipped": 1}


def test_a_skip_record_is_a_skipped_attempt_whatever_else_it_holds(tmp_path):
  folders = builders.write_evaluations(tmp_path, per_setting=1)
  rewrite(
      folders[0],
      "ST",
      1,
      lambda record: record.update(skipped=True, skip_kind="setup_infra"),
      run_ts=builders.EARLIER_RUN_TS,
  )
  two_invocations(folders[0])

  assert attempts_of(folders) == {"scored": 1, "skipped": 1}


# ---------------------------------------------------------------------------
# The settings of the action model that the cases ran under.
# ---------------------------------------------------------------------------


def test_cases_run_again_under_a_larger_context_window_are_listed_apart(
    evaluation_folders, tmp_path, monkeypatch
):
  # Ten cases were run again with a larger window; their result files record
  # it, and the entry lists both settings with their numbers of tasks.
  monkeypatch.setattr(run_folders, "changed_paths", lambda *_: [])
  folders = builders.write_evaluations(tmp_path)

  def larger_window(record):
    behavior = record["multiverse_inference_identity"]["action_model_behavior"]
    behavior["context_window"] = 524288

  for position in range(1, 11):
    rewrite(folders[0], "ST", position, larger_window)

  document, members, collected = build(folders)

  assert collected.errors == []
  assert document["run"]["action_model_behavior"] == [
      {"tasks": 390, "settings": builders.MODEL_SETTINGS},
      {
          "tasks": 10,
          "settings": {**builders.MODEL_SETTINGS, "context_window": 524288},
      },
  ]
  assert fmt.check_submission(document, REFERENCE, require_url=False) != []
  score_path, archive_path = submit.write_submission(
      document, members, str(tmp_path / "out")
  )
  assert fmt.check_submission(document, REFERENCE, require_url=False) == []
  with open(archive_path, "rb") as handle:
    assert fmt.check_archive(document, handle, REFERENCE) == []


def test_cases_under_two_instruction_placements_are_refused(tmp_path):
  folders = builders.write_evaluations(tmp_path, per_setting=2)
  rewrite(
      folders[0],
      "ST",
      1,
      lambda record: record.update(developer_instruction_placement="user"),
  )

  document, _, collected = build(folders)

  assert document is None
  assert collected.errors == [
      "the cases do not share one developer_instruction_placement: found"
      ' "system", "user"'
  ]


# ---------------------------------------------------------------------------
# The context window a model server reported.
# ---------------------------------------------------------------------------


def invocation_with_served_window(length, model="trial-model-001", **serving):
  """An invocation that recorded how its model server served a model."""
  return {
      **builders.invocation(),
      "vllm_routing": {
          "endpoints": [
              {"configured_models": [model]},
              {"served_models": {model: {"max_model_len": length, **serving}}},
          ]
      },
  }


def test_the_served_window_of_a_model_is_read_from_the_invocation():
  invocation = invocation_with_served_window(262144)

  assert run_folders.served_context_window(invocation, "trial-model-001") == (
      262144
  )
  assert run_folders.served_context_window(invocation, "other") is None
  for nothing in (
      {},
      {"vllm_routing": None},
      {"vllm_routing": {"endpoints": 3}},
  ):
    assert run_folders.served_context_window(nothing, "trial-model-001") is None


def test_a_declared_window_that_the_server_served_is_accepted(tmp_path):
  folders = builders.write_evaluations(tmp_path, per_setting=1)
  builders.write_metadata(folders[0], [invocation_with_served_window(262144)])

  _, collected = collect(folders[0])

  assert collected.errors == []


def test_a_declared_window_the_server_did_not_serve_is_refused(tmp_path):
  # The configuration says 262144; the server ran with half of it.
  folders = builders.write_evaluations(tmp_path, per_setting=1)
  builders.write_metadata(folders[0], [invocation_with_served_window(131072)])

  _, collected = collect(folders[0])

  assert only_error(collected) == (
      f"trial-ST: {sample_of('ST', 1)}: the model server reported a context"
      " window of 131072 tokens, and the model configuration declares 262144;"
      " declare the window the server serves"
  )


def test_the_declared_serving_of_a_model_joins_its_settings(tmp_path):
  # The parsers and the precision of a self-hosted model decide what the
  # model's output becomes; the invocation records them, the result file not.
  folders = builders.write_evaluations(tmp_path, per_setting=1)
  builders.write_metadata(
      folders[0],
      [
          invocation_with_served_window(
              262144,
              repository="trial-lab/trial-model",
              revision="0123abc",
              quantization="fp8",
              tool_call_parser="hermes",
              reasoning_parser=None,
              gpu_memory_utilization=0.9,
          )
      ],
  )

  _, collected = collect(folders[0])

  assert collected.errors == []
  (member,) = collected.members.values()
  assert json.loads(member)["action_model_behavior"] == {
      **builders.MODEL_SETTINGS,
      "repository": "trial-lab/trial-model",
      "revision": "0123abc",
      "quantization": "fp8",
      "tool_call_parser": "hermes",
  }
  assert list(collected.model_settings.values()) == [1]


def test_an_invocation_without_a_serving_record_adds_nothing(tmp_path):
  folders = builders.write_evaluations(tmp_path, per_setting=1)

  _, collected = collect(folders[0])

  (member,) = collected.members.values()
  assert json.loads(member)["action_model_behavior"] == builders.MODEL_SETTINGS
  assert run_folders.serving_settings(builders.invocation(), "any") == {}
