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

"""Tests for the `multiverse submit` command."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

from click.testing import CliRunner
from multiverse_cli import commands
from multiverse_cli import release
import pytest

from multiverse.leaderboard import publish
from multiverse.leaderboard import run_folders
from multiverse.leaderboard import submission_format as fmt
from multiverse.leaderboard import submit
from multiverse.verification import scoring
from tests.unittests.multiverse.leaderboard import builders

REPO_ROOT = Path(__file__).resolve().parents[4]
REFERENCE = builders.REFERENCE
ENTRY_ID = builders.ENTRY_ID
ENTRY_OPTIONS = [
    "--model_name",
    builders.MODEL_NAME,
    "--model_developer",
    "Trial Lab",
    "--model_access",
    "open",
    "--model_url",
    builders.MODEL_URL,
    "--submitter",
    "Trial Lab",
]
ARCHIVE_URL = builders.ARCHIVE_URL
PULL_URL = f"https://github.com/{publish.LEADERBOARD_REPOSITORY}/pull/7"


def run_main(folders, output, *options):
  """Run the command on evaluation folders, writing to `output`."""
  arguments = [*folders, *ENTRY_OPTIONS, "--output", str(output), *options]
  return submit.main(arguments)


def score_file(output):
  path = Path(output) / f"{ENTRY_ID}.json"
  return json.loads(path.read_text(encoding="utf-8"))


def archive_path(output):
  return Path(output) / f"{ENTRY_ID}.trajectories.tar.gz"


@pytest.fixture(autouse=True)
def nothing_leaves_this_machine(monkeypatch):
  """Fail a test that reaches the network without replacing these itself."""

  def unexpected(name):
    def fail(*arguments, **options):
      raise AssertionError(f"publish.{name} was called")

    return fail

  for name in (
      "upload_archive",
      "verify_archive_url",
      "github_token",
      "open_pull_request",
  ):
    monkeypatch.setattr(publish, name, unexpected(name))


@pytest.fixture
def no_git(monkeypatch):
  """Answer the question about the public code without running git."""
  monkeypatch.setattr(run_folders, "changed_paths", lambda *_: [])


class Publishing:
  """Replaces the network calls of `--publish` and records them."""

  def __init__(self, monkeypatch, *, token="trial-token", verify_error=None):
    self.uploads = []
    self.verified = []
    self.pull_requests = []
    self._verify_error = verify_error
    monkeypatch.setattr(publish, "upload_archive", self._upload)
    monkeypatch.setattr(publish, "verify_archive_url", self._verify)
    monkeypatch.setattr(publish, "github_token", lambda: token)
    monkeypatch.setattr(publish, "open_pull_request", self._open)

  def _upload(self, path, repository, entry_id):
    self.uploads.append((path, repository, entry_id))
    return ARCHIVE_URL

  def _verify(self, url, sha256, size):
    self.verified.append((url, sha256, size))
    if self._verify_error:
      raise publish.PublishError(self._verify_error)

  def _open(self, document, score_file_bytes, repository, token):
    # The document is changed in place later, so keep what was sent.
    sent = json.loads(json.dumps(document))
    self.pull_requests.append((sent, score_file_bytes, repository, token))
    return PULL_URL


# ---------------------------------------------------------------------------
# Without --publish.
# ---------------------------------------------------------------------------


def test_without_publish_main_writes_both_files_and_returns_0(
    evaluation_folders, tmp_path, capsys, no_git
):
  output = tmp_path / "submission"

  status = run_main(evaluation_folders, output)

  printed = capsys.readouterr().out
  assert status == 0
  assert sorted(os.listdir(output)) == [
      f"{ENTRY_ID}.json",
      f"{ENTRY_ID}.trajectories.tar.gz",
  ]
  document = score_file(output)
  archive = archive_path(output).read_bytes()
  assert fmt.check_submission(document, REFERENCE, require_url=False) == []
  assert document["trajectories"] == {
      "url": None,
      "sha256": fmt.sha256_hex(archive),
      "bytes": len(archive),
  }
  with open(archive_path(output), "rb") as handle:
    assert fmt.check_archive(document, handle, REFERENCE) == []
  # Without an address for the archive the file is not yet a submission.
  assert fmt.check_submission(document, REFERENCE) != []
  assert (
      "Checking 4 evaluations against the validation set of v1.1.0" in printed
  )
  assert f"All checks passed for {ENTRY_ID}." in printed
  assert re.search(r"Average\s+100\.0%\s+\(400 of 400\)", printed)
  assert re.search(r"MTIF\s+100\.0%\s+\(100 of 100\)", printed)
  assert str(output / f"{ENTRY_ID}.json") in printed
  assert "Nothing was sent." in printed


def test_the_score_file_on_disk_is_the_committed_byte_form(
    evaluation_folders, tmp_path, no_git
):
  output = tmp_path / "submission"

  assert run_main(evaluation_folders, output) == 0

  raw = (output / f"{ENTRY_ID}.json").read_bytes()
  assert raw == submit.score_file_bytes(json.loads(raw))
  assert raw.endswith(b"}\n")
  assert len(raw) < fmt.MAX_SCORE_FILE_BYTES


def test_two_runs_write_the_same_bytes(evaluation_folders, tmp_path, no_git):
  first, second = tmp_path / "first", tmp_path / "second"

  assert (
      run_main(evaluation_folders, first, "--model_url", "https://a.example")
      == 0
  )
  assert (
      run_main(
          reversed(evaluation_folders),
          second,
          "--model_url",
          "https://a.example",
      )
      == 0
  )

  assert archive_path(first).read_bytes() == archive_path(second).read_bytes()
  documents = [score_file(first), score_file(second)]
  assert documents[0]["entry"]["model"]["url"] == "https://a.example"
  for document in documents:
    # The date of today, which may change between the two runs.
    del document["entry"]["submitted_on"]
  assert documents[0] == documents[1]


def test_failed_cases_lower_the_printed_rates(tmp_path, capsys, no_git):
  def fail_the_first_ten(record):
    if int(record["sample_id"].split("_")[0]) <= 10:
      record["final_assertion_outcome"] = False

  folders = [
      builders.write_evaluation(
          tmp_path,
          setting,
          change=fail_the_first_ten if setting == "MT" else None,
      )
      for setting in fmt.SETTINGS
  ]

  status = run_main(folders, tmp_path / "submission")

  printed = capsys.readouterr().out
  assert status == 0
  assert re.search(r"Average\s+97\.5%\s+\(390 of 400\)", printed)
  assert re.search(r"MT\s+90\.0%\s+\(90 of 100\)", printed)
  assert score_file(tmp_path / "submission")["summary"]["MT"] == {
      "passed": 90,
      "scored": 100,
  }


def test_a_commit_this_checkout_does_not_have_is_mentioned(
    evaluation_folders, tmp_path, capsys
):
  # Not replaced here: git is asked about a commit that does not exist.
  status = run_main(evaluation_folders, tmp_path / "submission")

  printed = capsys.readouterr().out
  assert status == 0
  assert "this checkout does not have the commit of the run" in printed
  document = score_file(tmp_path / "submission")
  assert document["run"]["code"]["changed_paths"] is None


def test_the_paths_that_differ_from_the_public_code_are_printed(
    evaluation_folders, tmp_path, capsys, monkeypatch
):
  asked = []

  def changed_paths(repository, commits):
    asked.append((repository, commits))
    return ["multiverse/model_registry/configs/trial_model.yaml"]

  monkeypatch.setattr(run_folders, "changed_paths", changed_paths)

  status = run_main(evaluation_folders, tmp_path / "submission")

  printed = capsys.readouterr().out
  assert status == 0
  assert asked == [(str(submit.config.PROJECT_ROOT), [builders.COMMIT])]
  assert "differs from the public code:" in printed
  assert "  multiverse/model_registry/configs/trial_model.yaml" in printed


def test_message_parts_left_out_of_the_archive_are_mentioned(
    tmp_path, capsys, no_git
):
  def with_an_unknown_message(record):
    record["model_logs"].insert(2, {"type": "harness_event", "data": {}})

  folders = [
      builders.write_evaluation(
          tmp_path, setting, change=with_an_unknown_message
      )
      for setting in fmt.SETTINGS
  ]

  status = run_main(folders, tmp_path / "submission")

  assert status == 0
  assert (
      "Note: left out of the archive: 400 x message of type 'harness_event'"
      in capsys.readouterr().out
  )


def test_evaluations_by_name_and_the_default_output_folder(
    evaluation_folders, tmp_path, monkeypatch, no_git
):
  results = Path(evaluation_folders[0]).parent
  monkeypatch.setattr(submit.config, "RESULTS_DIR", results)
  monkeypatch.setattr(submit.config, "OUTPUT_DIR", tmp_path / "output")
  monkeypatch.chdir(tmp_path)
  names = [Path(folder).name for folder in evaluation_folders]

  status = submit.main([*names, *ENTRY_OPTIONS])

  written = tmp_path / "output" / "submissions" / ENTRY_ID
  assert status == 0
  assert sorted(os.listdir(written)) == [
      f"{ENTRY_ID}.json",
      f"{ENTRY_ID}.trajectories.tar.gz",
  ]


# ---------------------------------------------------------------------------
# The four evaluations in the folder of one name.
# ---------------------------------------------------------------------------


@pytest.fixture
def group_of_evaluations(evaluation_folders, tmp_path, monkeypatch):
  """The four evaluations as `my-model/<SETTING>` under a results directory.

  Returns the results directory, which is the configured one.
  """
  results = tmp_path / "output" / "results"
  for setting, folder in zip(fmt.SETTINGS, evaluation_folders):
    shutil.copytree(folder, results / "my-model" / setting)
  monkeypatch.setattr(submit.config, "RESULTS_DIR", results)
  monkeypatch.setattr(submit.config, "OUTPUT_DIR", tmp_path / "output")
  monkeypatch.chdir(tmp_path)
  return results


def test_the_name_of_a_group_stands_for_its_four_evaluations(
    group_of_evaluations, evaluation_folders, tmp_path, capsys, no_git
):
  status = submit.main(["my-model", *ENTRY_OPTIONS])

  printed = capsys.readouterr().out
  written = tmp_path / "output" / "submissions" / ENTRY_ID
  assert status == 0, printed
  assert (
      "Checking 4 evaluations against the validation set of v1.1.0" in printed
  )
  # The progress lines name each run with its group.
  for setting in fmt.SETTINGS:
    assert f"  my-model/{setting}: read 100 of 100 cases" in printed
  assert f"All checks passed for {ENTRY_ID}." in printed
  assert re.search(r"Average\s+100\.0%\s+\(400 of 400\)", printed)
  # The folders do not reach the files: they are those of four evaluations
  # in folders of their own.
  run_main(evaluation_folders, tmp_path / "flat")
  for name in (f"{ENTRY_ID}.json", f"{ENTRY_ID}.trajectories.tar.gz"):
    assert (written / name).read_bytes() == (
        tmp_path / "flat" / name
    ).read_bytes()


def test_a_group_is_given_by_the_path_of_its_folder(
    group_of_evaluations, tmp_path, capsys, no_git
):
  for position, group in enumerate((
      str(group_of_evaluations / "my-model"),
      str(group_of_evaluations / "my-model") + os.sep,
      os.path.join("output", "results", "my-model"),
  )):
    status = run_main([group], tmp_path / f"submission-{position}")

    printed = capsys.readouterr().out
    assert status == 0, printed
    assert "Checking 4 evaluations against" in printed
    assert "  my-model/MTIF: read 100 of 100 cases" in printed


def test_the_settings_of_a_group_are_given_one_by_one(
    group_of_evaluations, tmp_path, capsys, no_git
):
  # Names of two components, in any order, and one of them as a path.
  names = [
      "my-model/MTIF",
      "my-model/ST",
      str(group_of_evaluations / "my-model" / "MT"),
      "my-model/IF",
  ]

  status = run_main(names, tmp_path / "submission")

  printed = capsys.readouterr().out
  assert status == 0, printed
  assert "Checking 4 evaluations against" in printed


def test_a_group_without_one_of_its_settings_names_what_is_missing(
    group_of_evaluations, tmp_path, capsys, no_git
):
  shutil.rmtree(group_of_evaluations / "my-model" / "MTIF")
  # The folder of a setting that no run has written into is no evaluation.
  shutil.rmtree(group_of_evaluations / "my-model" / "MT")
  (group_of_evaluations / "my-model" / "MT").mkdir()
  output = tmp_path / "submission"

  status = run_main(["my-model"], output)

  printed = capsys.readouterr().out
  assert status == 1
  assert not output.exists()
  assert "Checking 2 evaluations against" in printed
  assert (
      "  - no evaluation of MT, MTIF: a submission needs one finished"
      " evaluation of each of ST, IF, MT, MTIF"
      in printed
  )


def test_a_group_and_a_folder_of_one_of_its_settings_are_two_evaluations(
    group_of_evaluations, evaluation_folders, tmp_path, capsys, no_git
):
  status = run_main(["my-model", evaluation_folders[0]], tmp_path / "none")

  printed = capsys.readouterr().out
  assert status == 1
  assert "Checking 5 evaluations against" in printed
  assert (
      "  - trial-ST: a second evaluation of ST; give one evaluation per setting"
      in printed
  )


def test_the_settings_of_two_groups_are_told_apart(
    group_of_evaluations, tmp_path, capsys, no_git
):
  """A problem names the run with its group, also for a folder that is not
  under the results directory."""
  elsewhere = tmp_path / "copies" / "other-model"
  shutil.copytree(group_of_evaluations / "my-model", elsewhere)
  for group in (group_of_evaluations / "my-model", elsewhere):
    skipped = builders.result_record(builders.task_ids_of("IF")[0], 1)
    del skipped["final_assertion_outcome"]
    skipped.update(skipped=True, skip_kind="transient_infra", skip_reason="429")
    builders.write_result(group / "IF", skipped)

  status = run_main(["my-model", str(elsewhere)], tmp_path / "none")

  printed = capsys.readouterr().out
  assert status == 1
  assert "  - my-model/IF: 1 cases are not scored" in printed
  assert "  - other-model/IF: 1 cases are not scored" in printed
  assert (
      "  - other-model/ST: a second evaluation of ST; give one evaluation per"
      " setting"
      in printed
  )


def test_a_folder_that_holds_no_evaluation_and_no_setting_says_so(
    group_of_evaluations, tmp_path, capsys, no_git
):
  # Folders under the results directory that are neither a run nor a group:
  # an empty one, and one whose setting folder holds no run.
  (group_of_evaluations / "empty").mkdir()
  (group_of_evaluations / "not-started" / "ST" / "model").mkdir(parents=True)
  output = tmp_path / "submission"

  status = run_main(["my-model", "empty", "not-started"], output)

  printed = capsys.readouterr().out
  assert status == 1
  assert not output.exists()
  for name in ("empty", "not-started"):
    assert (
        f"  - {name}: no readable run_metadata.json, in the folder or in a"
        " task setting folder (ST, IF, MT, MTIF) inside it; is this an"
        " evaluation folder?"
        in printed
    )
  # The four evaluations of the group were read and are not the problem.
  assert "Checking 4 evaluations against" in printed
  assert "my-model/" not in printed.split("cannot be submitted:")[1]


def test_a_name_of_no_folder_is_reported_as_before(
    group_of_evaluations, tmp_path, capsys
):
  status = run_main(["my-model-ST", "my-modle"], tmp_path / "submission")

  printed = capsys.readouterr().out
  assert status == 1
  # There is no expansion of a flat name into the settings of a group.
  for name in ("my-model-ST", "my-modle"):
    assert (
        f"  - {name}: no readable run_metadata.json; is this an evaluation"
        " folder?"
        in printed
    )


def test_action_model_selects_the_model_to_submit(tmp_path, capsys, no_git):
  folders = []
  for setting in fmt.SETTINGS:
    folders.append(builders.write_evaluation(tmp_path, setting))

    def of_other_model(record):
      for identity in (
          "multiverse_inference_identity",
          "multiverse_scoring_identity",
      ):
        record[identity]["action_model"] = "other_model"

    builders.write_evaluation(
        tmp_path, setting, model_dir="other-model", change=of_other_model
    )

  assert run_main(folders, tmp_path / "none") == 1
  assert "select one with --action_model" in capsys.readouterr().out
  assert not (tmp_path / "none").exists()

  status = run_main(folders, tmp_path / "one", "--action_model", "other_model")

  assert status == 0
  assert score_file(tmp_path / "one")["run"]["action_model"] == "other_model"


# ---------------------------------------------------------------------------
# Evaluations that cannot be submitted.
# ---------------------------------------------------------------------------


def test_with_unusable_folders_main_returns_1_and_writes_nothing(
    tmp_path, capsys, no_git
):
  folders = builders.write_evaluations(tmp_path / "results", per_setting=3)
  skipped = builders.result_record(builders.task_ids_of("IF")[0], 1)
  del skipped["final_assertion_outcome"]
  skipped.update(skipped=True, skip_kind="transient_infra", skip_reason="429")
  builders.write_result(folders[1], skipped)
  builders.write_metadata(folders[2], [builders.invocation(dirty=True)])
  output = tmp_path / "submission"

  status = run_main(folders, output)

  printed = capsys.readouterr().out
  assert status == 1
  assert not output.exists()
  assert "These evaluations cannot be submitted:" in printed
  assert "  - trial-IF: 1 cases are not scored" in printed
  assert "  - an evaluation ran from code with uncommitted changes" in printed
  assert "All checks passed" not in printed


def test_at_most_ten_notes_of_the_evaluations_are_printed(
    tmp_path, capsys, monkeypatch
):
  collected = run_folders.Collected(
      warnings=[f"note {number}" for number in range(1, 13)],
      errors=["trial-ST: a problem"],
  )
  monkeypatch.setattr(
      submit, "build_submission", lambda *_, **options: (None, {}, collected)
  )

  status = run_main(["trial-ST"], tmp_path / "submission")

  printed = capsys.readouterr().out
  assert status == 1
  assert "Note: note 1\n" in printed
  assert "Note: note 10\n" in printed
  assert "note 11" not in printed
  assert "  - trial-ST: a problem" in printed


def test_folders_that_are_not_evaluations(tmp_path, capsys):
  (tmp_path / "empty").mkdir()
  output = tmp_path / "submission"

  status = run_main([str(tmp_path / "empty"), "no-such-evaluation"], output)

  printed = capsys.readouterr().out
  assert status == 1
  assert not output.exists()
  assert "  - empty: no readable run_metadata.json" in printed
  assert "  - no-such-evaluation: no readable run_metadata.json" in printed


def test_incomplete_evaluations_do_not_pass_the_checks(
    tmp_path, capsys, no_git
):
  folders = builders.write_evaluations(tmp_path / "results", per_setting=3)

  status = run_main(folders, tmp_path / "submission")

  printed = capsys.readouterr().out
  assert status == 1
  assert "The submission does not pass the leaderboard's checks:" in printed
  assert "  - 388 validation tasks have no result" in printed
  assert "All checks passed" not in printed
  assert "Nothing was sent" not in printed


def test_a_submission_that_fails_the_checks_leaves_no_files(tmp_path, no_git):
  folders = builders.write_evaluations(tmp_path / "results", per_setting=3)
  output = tmp_path / "submission"

  assert run_main(folders, output) == 1

  # Nothing that looks like a finished submission stays behind.
  assert not output.exists() or os.listdir(output) == []


def test_a_run_with_settings_the_leaderboard_does_not_accept(
    tmp_path, capsys, no_git
):
  def other_verifier(record):
    record["multiverse_scoring_identity"]["verifier_model"] = "gemini_3_flash"
    record["verifier_model"] = "gemini_3_flash"

  folders = [
      builders.write_evaluation(
          tmp_path / "results", setting, change=other_verifier
      )
      for setting in fmt.SETTINGS
  ]

  status = run_main(folders, tmp_path / "submission")

  printed = capsys.readouterr().out
  assert status == 1
  # Found in the score file, and again in every trajectory of the archive.
  assert (
      "  - run.verifier_model is 'gemini_3_flash'; the leaderboard requires"
      " 'gemini_3_1_pro_high'"
      in printed
  )
  assert re.search(
      r"  - [a-z0-9]{32}: verifier_model is 'gemini_3_flash'; the leaderboard",
      printed,
  )
  assert "All checks passed" not in printed


# ---------------------------------------------------------------------------
# The options.
# ---------------------------------------------------------------------------


def test_publish_without_a_trajectory_address_returns_2(tmp_path, capsys):
  output = tmp_path / "submission"

  # Decided before any folder is read: these do not exist.
  status = run_main(["no-such-evaluation"], output, "--publish")

  assert status == 2
  assert "--publish needs the trajectory archive at a public address" in (
      capsys.readouterr().out
  )
  assert not output.exists()


@pytest.mark.parametrize("publish_option", [[], ["--publish"]])
def test_two_trajectory_addresses_return_2(tmp_path, capsys, publish_option):
  output = tmp_path / "submission"

  status = run_main(
      ["no-such-evaluation"],
      output,
      *publish_option,
      "--trajectories_url",
      ARCHIVE_URL,
      "--trajectories_repo",
      "trial-lab/trajectories",
  )

  assert status == 2
  assert "not both" in capsys.readouterr().out
  assert not output.exists()


@pytest.mark.parametrize(
    "arguments",
    [
        ["trial-ST"],
        ["trial-ST", *ENTRY_OPTIONS[:-2]],
        [*ENTRY_OPTIONS],
        ["trial-ST", *ENTRY_OPTIONS[:5], "partly", *ENTRY_OPTIONS[6:]],
        ["trial-ST", *ENTRY_OPTIONS, "--no_such_option"],
    ],
)
def test_arguments_the_command_does_not_accept(arguments, capsys):
  with pytest.raises(SystemExit) as stopped:
    submit.main(arguments)

  assert stopped.value.code == 2
  assert "usage: multiverse submit" in capsys.readouterr().err


def test_help_describes_the_command(capsys, monkeypatch):
  monkeypatch.setenv("COLUMNS", "200")
  with pytest.raises(SystemExit) as stopped:
    submit.main(["--help"])

  printed = capsys.readouterr().out
  assert stopped.value.code == 0
  for option in (
      "--model_name",
      "--model_developer",
      "--model_access",
      "--submitter",
      "--action_model",
      "--output",
      "--publish",
      "--trajectories_url",
      "--trajectories_repo",
      "--leaderboard_repo",
  ):
    assert option in printed
  assert "Without --publish nothing leaves this machine" in printed


def test_the_module_runs_as_a_command_and_exits_with_its_status():
  # In a process of its own, as `multiverse submit` starts it. The status 2
  # is decided before any evaluation is read.
  environment = {
      **os.environ,
      "PYTHONPATH": os.pathsep.join([str(REPO_ROOT / "cli"), str(REPO_ROOT)]),
  }

  completed = subprocess.run(
      [
          sys.executable,
          "-m",
          "multiverse.leaderboard.submit",
          "no-such-evaluation",
          *ENTRY_OPTIONS,
          "--publish",
      ],
      env=environment,
      capture_output=True,
      text=True,
      check=False,
  )

  assert completed.returncode == 2, completed.stderr
  assert "--publish needs the trajectory archive" in completed.stdout


def test_multiverse_submit_hands_its_arguments_to_the_module(monkeypatch):
  started = []

  def run(command, **options):
    started.append((command, options))
    return subprocess.CompletedProcess(command, 2)

  monkeypatch.setattr(commands.subprocess, "run", run)
  arguments = [
      "trial-ST",
      "--model_name",
      "Trial Model",
      "--publish",
      "--no_such_option",
      "--help",
  ]

  result = CliRunner().invoke(commands.cli, ["submit", *arguments])

  # The options, also --help and unknown ones, are left to the module.
  assert started == [(
      [sys.executable, "-m", "multiverse.leaderboard.submit", *arguments],
      {"check": False},
  )]
  assert result.exit_code == 2


# ---------------------------------------------------------------------------
# With --publish.
# ---------------------------------------------------------------------------


def test_publish_with_an_address_opens_the_pull_request(
    evaluation_folders, tmp_path, capsys, monkeypatch, no_git
):
  sent = Publishing(monkeypatch)
  output = tmp_path / "submission"

  status = run_main(
      evaluation_folders, output, "--publish", "--trajectories_url", ARCHIVE_URL
  )

  printed = capsys.readouterr().out
  assert status == 0
  document = score_file(output)
  archive = archive_path(output).read_bytes()
  # The address is checked against the archive that was just written.
  assert sent.uploads == []
  assert sent.verified == [(ARCHIVE_URL, fmt.sha256_hex(archive), len(archive))]
  # The score file on disk and the one in the pull request have the address.
  assert document["trajectories"]["url"] == ARCHIVE_URL
  assert fmt.check_submission(document, REFERENCE) == []
  ((sent_document, sent_bytes, repository, token),) = sent.pull_requests
  assert sent_document == document
  assert sent_bytes == (output / f"{ENTRY_ID}.json").read_bytes()
  assert repository == publish.LEADERBOARD_REPOSITORY
  assert token == "trial-token"
  assert f"Submitted. Pull request: {PULL_URL}" in printed
  assert "Nothing was sent" not in printed


def test_publish_with_a_repository_uploads_the_archive_first(
    evaluation_folders, tmp_path, monkeypatch, no_git
):
  sent = Publishing(monkeypatch)
  output = tmp_path / "submission"

  status = run_main(
      evaluation_folders,
      output,
      "--publish",
      "--trajectories_repo",
      "trial-lab/trajectories",
      "--leaderboard_repo",
      "trial-lab/leaderboard-copy",
  )

  assert status == 0
  assert sent.uploads == [
      (str(archive_path(output)), "trial-lab/trajectories", ENTRY_ID)
  ]
  assert [url for url, _, _ in sent.verified] == [ARCHIVE_URL]
  assert score_file(output)["trajectories"]["url"] == ARCHIVE_URL
  assert sent.pull_requests[0][2] == "trial-lab/leaderboard-copy"


def test_publish_stops_when_the_address_does_not_return_the_archive(
    evaluation_folders, tmp_path, capsys, monkeypatch, no_git
):
  sent = Publishing(monkeypatch, verify_error="its size or sha256 differs")
  output = tmp_path / "submission"

  status = run_main(
      evaluation_folders, output, "--publish", "--trajectories_url", ARCHIVE_URL
  )

  printed = capsys.readouterr().out
  assert status == 1
  assert "The submission was not sent: its size or sha256 differs" in printed
  assert sent.pull_requests == []
  # The score file does not name an address that was not confirmed.
  assert score_file(output)["trajectories"]["url"] is None


def test_publish_stops_when_the_upload_fails(
    evaluation_folders, tmp_path, capsys, monkeypatch, no_git
):
  sent = Publishing(monkeypatch)

  def refuse(path, repository, entry_id):
    raise publish.PublishError("The upload to the Hub repository failed")

  monkeypatch.setattr(publish, "upload_archive", refuse)

  status = run_main(
      evaluation_folders,
      tmp_path / "submission",
      "--publish",
      "--trajectories_repo",
      "trial-lab/trajectories",
  )

  assert status == 1
  assert "The submission was not sent: The upload to the Hub" in (
      capsys.readouterr().out
  )
  assert sent.verified == []
  assert sent.pull_requests == []


@pytest.mark.parametrize(
    "url",
    [
        "http://example.org/trajectories.tar.gz",
        "file:///tmp/trajectories.tar.gz",
    ],
)
def test_publish_stops_at_an_address_that_is_not_https(
    evaluation_folders, tmp_path, capsys, monkeypatch, no_git, url
):
  sent = Publishing(monkeypatch)
  output = tmp_path / "submission"

  status = run_main(
      evaluation_folders, output, "--publish", "--trajectories_url", url
  )

  assert status == 1
  assert "The submission was not sent: trajectories.url must be an https" in (
      capsys.readouterr().out
  )
  assert sent.pull_requests == []
  assert score_file(output)["trajectories"]["url"] is None


def test_publish_without_a_github_token_says_how_to_add_the_file_by_hand(
    evaluation_folders, tmp_path, capsys, monkeypatch, no_git
):
  sent = Publishing(monkeypatch, token=None)
  output = tmp_path / "submission"

  status = run_main(
      evaluation_folders, output, "--publish", "--trajectories_url", ARCHIVE_URL
  )

  printed = capsys.readouterr().out
  assert status == 1
  assert sent.pull_requests == []
  assert "The submission was not sent: No GitHub token" in printed
  assert str(output / f"{ENTRY_ID}.json") in printed
  assert f"submissions/v1.1.0/{ENTRY_ID}.json" in printed
  assert f"https://github.com/{publish.LEADERBOARD_REPOSITORY}" in printed
  # The file to add by hand is complete: it names the confirmed address.
  assert fmt.check_submission(score_file(output), REFERENCE) == []


def test_publish_reports_a_pull_request_that_github_refuses(
    evaluation_folders, tmp_path, capsys, monkeypatch, no_git
):
  Publishing(monkeypatch)

  def refuse(document, score_file_bytes, repository, token):
    raise publish.PublishError("GitHub refused to open the pull request: 422")

  monkeypatch.setattr(publish, "open_pull_request", refuse)

  status = run_main(
      evaluation_folders,
      tmp_path / "submission",
      "--publish",
      "--trajectories_url",
      ARCHIVE_URL,
  )

  printed = capsys.readouterr().out
  assert status == 1
  assert "The submission was not sent: GitHub refused to open" in printed
  assert "Submitted." not in printed


def test_publish_does_nothing_for_evaluations_that_cannot_be_submitted(
    tmp_path, monkeypatch, no_git
):
  sent = Publishing(monkeypatch)
  folders = builders.write_evaluations(tmp_path / "results", per_setting=3)

  status = run_main(
      folders,
      tmp_path / "submission",
      "--publish",
      "--trajectories_repo",
      "trial-lab/trajectories",
  )

  assert status == 1
  assert sent.uploads == []
  assert sent.verified == []
  assert sent.pull_requests == []


# ---------------------------------------------------------------------------
# The reference, and the two files.
# ---------------------------------------------------------------------------


def test_load_reference_describes_the_validation_set_of_the_release():
  reference = submit.load_reference()

  assert reference == REFERENCE
  assert (reference["release"], reference["split"]) == ("v1.1.0", "validation")
  assert (submit.RELEASE, submit.SPLIT) == ("v1.1.0", "validation")
  assert len(reference["tasks"]) == 400
  assert set(reference["datasets"]) == set(fmt.SETTINGS)
  for setting in fmt.SETTINGS:
    dataset = reference["datasets"][setting]
    assert dataset["tasks"] == len(builders.task_ids_of(setting)) == 100
    assert re.fullmatch(r"[0-9a-f]{64}", dataset["sha256"])
  assert len({d["sha256"] for d in reference["datasets"].values()}) == 4
  for task_id, task in reference["tasks"].items():
    assert re.fullmatch(r"[a-z0-9]{32}", task_id)
    assert task["setting"] in fmt.SETTINGS
    # The required checks apply to every task, in the order of the format.
    assert task["checks"][:2] == list(fmt.REQUIRED_CHECKS)
    assert task["checks"] == [c for c in fmt.CHECKS if c in task["checks"]]
  for field in (
      "api_version",
      "user_simulator_model",
      "verifier_model",
      "verifier_votes",
      "max_model_calls_allowed",
  ):
    assert field in reference


def test_the_reference_requires_what_an_evaluation_runs_by_default():
  # The guide tells a submitter to keep the default settings. If a default
  # changes, no run with it passes the checks until the reference follows.
  assert REFERENCE["api_version"] == release.DEFAULT_API_VERSION
  assert REFERENCE["user_simulator_model"] == (
      release.DEFAULT_USER_SIMULATOR_MODEL
  )
  assert REFERENCE["verifier_model"] == release.DEFAULT_VERIFIER_MODEL
  assert REFERENCE["verifier_votes"] == scoring.VERIFIER_VOTES
  assert REFERENCE["max_model_calls_allowed"] == (
      submit.config.MAX_MODEL_CALLS_ALLOWED
  )


def test_write_submission_writes_the_archive_and_describes_it(tmp_path):
  document, members = builders.submission()
  document["trajectories"] = {"url": None, "sha256": "", "bytes": 0}
  output = tmp_path / "new" / "folder"

  score_path, written_archive = submit.write_submission(
      document, members, str(output)
  )

  assert score_path == str(output / f"{ENTRY_ID}.json")
  assert written_archive == str(output / f"{ENTRY_ID}.trajectories.tar.gz")
  archive = Path(written_archive).read_bytes()
  assert document["trajectories"] == {
      "url": None,
      "sha256": fmt.sha256_hex(archive),
      "bytes": len(archive),
  }
  assert json.loads(Path(score_path).read_text(encoding="utf-8")) == document
  with open(written_archive, "rb") as handle:
    assert dict(fmt.read_archive(handle, ENTRY_ID)) == members


def test_score_file_bytes_keeps_text_as_it_is_and_ends_with_a_newline():
  document = {"format": fmt.FORMAT, "entry": {"model": {"name": "Modèle 模型"}}}

  data = submit.score_file_bytes(document)

  assert data.decode("utf-8") == (
      '{\n "format": "multiverse-leaderboard-submission",\n "entry": {\n'
      '  "model": {\n   "name": "Modèle 模型"\n  }\n }\n}\n'
  )


def test_model_id_names_the_entry_and_its_files(
    evaluation_folders, tmp_path, no_git
):
  output = tmp_path / "submission"

  assert run_main(evaluation_folders, output, "--model_id", "other_id") == 0

  assert sorted(os.listdir(output)) == [
      "other_id-bare.json",
      "other_id-bare.trajectories.tar.gz",
  ]


def test_main_prints_how_many_tasks_were_run_again(
    evaluation_folders, tmp_path, capsys, no_git
):
  assert run_main(evaluation_folders, tmp_path / "submission") == 0

  printed = capsys.readouterr().out
  assert (
      "Tasks run again after a scored result: 0; tasks retried after an"
      " infrastructure failure: 0. The newest result of a task is the one"
      " submitted."
  ) in printed
  tasks = score_file(tmp_path / "submission")["tasks"]
  assert {json.dumps(task["attempts"]) for task in tasks.values()} == {
      '{"scored": 1, "skipped": 0}'
  }


def test_the_command_needs_the_page_of_the_model(tmp_path, capsys):
  arguments = [
      argument
      for argument in ENTRY_OPTIONS
      if argument not in ("--model_url", builders.MODEL_URL)
  ]

  with pytest.raises(SystemExit) as stopped:
    submit.main([str(tmp_path), *arguments])

  assert stopped.value.code == 2
  assert "--model_url" in capsys.readouterr().err
