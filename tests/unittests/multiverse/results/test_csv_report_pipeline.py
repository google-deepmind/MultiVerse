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

"""Pipeline tests beyond the parsing cases in test_csv_report.py."""

import json
import os
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd

from multiverse import config as multiverse_config
from multiverse.results import csv_report as generate_csv


def _write_result_json(
    directory: str, sample_id: str, model_name: str, **extra
):
  """Write a result JSON of `model_name` as <directory>/<sample>.json."""
  os.makedirs(directory, exist_ok=True)
  payload = {
      "sample_id": sample_id,
      "query": f"query for {sample_id}",
      "model_name": model_name,
      "final_assertion_verdict": True,
      **extra,
  }
  with open(os.path.join(directory, f"{sample_id}.json"), "w") as f:
    json.dump(payload, f)


class TestListJsonFiles(unittest.TestCase):

  def test_finds_the_result_files_of_the_folder(self):
    with tempfile.TemporaryDirectory() as td:
      target = os.path.join(td, "00001_x.json")
      with open(target, "w") as file:
        json.dump({"sample_id": "00001_x", "model_name": "model"}, file)
      with open(os.path.join(td, "run_report.json"), "w") as file:
        json.dump({"publication_gate_passed": True}, file)
      open(os.path.join(td, "not_json.txt"), "w").close()
      results = generate_csv.list_json_files(td)
      self.assertEqual(results, [target])

  def test_excludes_the_records_of_the_run_and_the_files_of_subfolders(self):
    with tempfile.TemporaryDirectory() as td:
      _write_result_json(td, "00001_sample", "modelA")
      # The records a run keeps beside its result files. Those with a
      # timestamp have the form `<name>.<run_ts>.json` of a result file.
      for record in (
          "outcome_report.20260731_120000.json",
          "run_metadata.20260731_120000.json",
          "run_metadata.json",
          "scoring_disagreements.json",
      ):
        with open(os.path.join(td, record), "w") as file:
          json.dump(
              {
                  "publication_gate_passed": True,
                  "attempted": 1,
                  "scored": 1,
                  "sample_id": record.split(".")[0],
              },
              file,
          )
      os.makedirs(os.path.join(td, "_sessions"))
      with open(os.path.join(td, "_sessions", "trace.json"), "w") as file:
        json.dump({"session_id": "trace-only"}, file)
      # A file in a subfolder is no result file, whatever its name.
      _write_result_json(
          os.path.join(td, "another-folder"), "00002_sample", "modelA"
      )

      results = generate_csv.list_json_files(td)

      self.assertEqual(
          [os.path.basename(path) for path in results], ["00001_sample.json"]
      )

  def test_excludes_json_whose_sample_id_disagrees_with_filename(self):
    with tempfile.TemporaryDirectory() as td:
      with open(os.path.join(td, "00001_not-a-sample.json"), "w") as file:
        json.dump({"sample_id": "different", "model_name": "modelA"}, file)

      self.assertEqual(generate_csv.list_json_files(td), [])

  def test_empty_dir_returns_empty(self):
    with tempfile.TemporaryDirectory() as td:
      self.assertEqual(generate_csv.list_json_files(td), [])

  def test_excludes_hermes_skills_pool(self):
    """A hermes self-improving run defaults its skills pool to
    <eval>/hermes_skills/, whose .usage.json and curator-backup manifest.json
    must NOT be scooped up as phantom result rows."""
    with tempfile.TemporaryDirectory() as td:
      _write_result_json(td, "00000_real", "modelA")
      _write_result_json(td, "00001_real", "modelA")
      pool = os.path.join(td, "hermes_skills")
      backup = os.path.join(pool, ".curator_backups", "2026-06-13T00-00-00Z")
      os.makedirs(backup)
      with open(os.path.join(pool, ".usage.json"), "w") as f:
        json.dump({"some-skill": {"use_count": 3}}, f)
      with open(os.path.join(backup, "manifest.json"), "w") as f:
        json.dump({"id": "x", "skill_files": []}, f)

      results = generate_csv.list_json_files(td)

      self.assertEqual(len(results), 2, results)
      self.assertTrue(all("hermes_skills" not in r for r in results), results)


class TestGenerateCsvEmptyDir(unittest.TestCase):

  def test_no_files_returns_empty_df(self):
    with tempfile.TemporaryDirectory() as td:
      with patch.object(multiverse_config, "RESULTS_DIR", td):
        df = generate_csv.generate_csv("no-such-eval")
      self.assertTrue(df.empty)


class TestGenerateCsvHappyPath(unittest.TestCase):

  def test_one_row_for_each_sample_with_the_columns_of_the_model(self):
    with tempfile.TemporaryDirectory() as td:
      eval_dir = os.path.join(td, "my-eval")
      _write_result_json(
          eval_dir,
          "00001_s1",
          "modelA",
          verifier_dblevel_verdict=True,
      )
      _write_result_json(
          eval_dir,
          "00002_s2",
          "modelA",
          verifier_dblevel_verdict=False,
      )
      with patch.object(multiverse_config, "RESULTS_DIR", td):
        df = generate_csv.generate_csv("my-eval")
      # one row per sample_id, columns prefixed by the name of the model
      self.assertEqual(list(df["sample_id"]), ["00001_s1", "00002_s2"])
      value_columns = [
          column
          for column in df.columns
          if column not in ("sample_id", "query")
      ]
      self.assertTrue(value_columns)
      self.assertTrue(
          all(column.startswith("modelA_") for column in value_columns)
      )
      # the outcome column exists (regex format details covered in
      # test_csv_report.py).
      self.assertEqual(
          list(df["modelA_verifier_dblevel_verdict"]), [True, False]
      )

  def test_skipped_skeleton_preserved(self):
    with tempfile.TemporaryDirectory() as td:
      eval_dir = os.path.join(td, "skip-eval")
      _write_result_json(
          eval_dir,
          "00001_s1",
          "modelA",
          skipped=True,
          skip_reason="timeout",
      )
      with patch.object(multiverse_config, "RESULTS_DIR", td):
        df = generate_csv.generate_csv("skip-eval")
      self.assertEqual(len(df), 1)
      self.assertTrue(df.iloc[0]["modelA_skipped"])
      self.assertEqual(df.iloc[0]["modelA_skip_reason"], "timeout")

  def test_dimension_status_mapping_is_flattened(self):
    """Completion status survives JSON -> wide CSV as one scalar column per
    dimension."""
    with tempfile.TemporaryDirectory() as td:
      eval_dir = os.path.join(td, "status-eval")
      _write_result_json(
          eval_dir,
          "00001_s1",
          "modelA",
          verifier_dimension_status={
              "dblevel": "scored",
              "final_response": "not_applicable",
              "instruction": "scored",
          },
          verifier_dblevel_verdict=True,
          verifier_instruction_verdict=False,
      )
      with patch.object(multiverse_config, "RESULTS_DIR", td):
        df = generate_csv.generate_csv("status-eval")

    row = df.iloc[0]
    self.assertEqual(row["modelA_verifier_dblevel_status"], "scored")
    self.assertEqual(row["modelA_verifier_instruction_status"], "scored")
    self.assertEqual(
        json.loads(row["modelA_verifier_dimension_status"]),
        {
            "dblevel": "scored",
            "final_response": "not_applicable",
            "instruction": "scored",
        },
    )

  def test_writes_exact_cross_dimension_disagreement_ledger(self):
    with tempfile.TemporaryDirectory() as td:
      eval_dir = os.path.join(td, "ledger-eval")
      _write_result_json(
          eval_dir,
          "00001_hard-fail",
          "modelA",
          final_assertion_verdict=False,
          verifier_dblevel_verdict=True,
      )
      _write_result_json(
          eval_dir,
          "00002_db-fail",
          "modelA",
          verifier_dblevel_verdict=False,
      )
      _write_result_json(
          eval_dir,
          "00003_instruction-fail",
          "modelA",
          verifier_dblevel_verdict=True,
          verifier_instruction_verdict=False,
      )
      _write_result_json(
          eval_dir,
          "00004_final-response-fail",
          "modelA",
          verifier_dblevel_verdict=True,
          verifier_final_response_verdict=False,
      )
      _write_result_json(
          eval_dir,
          "00005_agrees",
          "modelA",
          verifier_dblevel_verdict=True,
          verifier_final_response_verdict=True,
      )

      with patch.object(multiverse_config, "RESULTS_DIR", td):
        generate_csv.generate_csv("ledger-eval")
        # The ledger that the summary wrote into the folder of the run is
        # no result file of the next summary.
        self.assertEqual(
            len(generate_csv.generate_csv("ledger-eval", force=True)), 5
        )

      with open(
          os.path.join(eval_dir, "scoring_disagreements.json"),
          encoding="utf-8",
      ) as ledger_file:
        ledger = json.load(ledger_file)

    self.assertEqual(ledger["schema_version"], 1)
    self.assertEqual(ledger["evaluation"], "ledger-eval")
    self.assertEqual(ledger["source_result_count"], 5)
    self.assertEqual(ledger["disagreement_record_count"], 4)
    self.assertEqual(
        ledger["category_counts"],
        {
            "hard_fail_db_pass": 1,
            "hard_pass_db_fail": 1,
            "hard_db_pass_instruction_fail": 1,
            "hard_db_pass_final_response_fail": 1,
        },
    )
    self.assertEqual(
        [(row["model_name"], row["sample_id"]) for row in ledger["records"]],
        [
            ("modelA", "00001_hard-fail"),
            ("modelA", "00002_db-fail"),
            ("modelA", "00003_instruction-fail"),
            ("modelA", "00004_final-response-fail"),
        ],
    )

  def test_corrupted_json_surfaces_as_skipped_row(self):
    with tempfile.TemporaryDirectory() as td:
      eval_dir = os.path.join(td, "corrupt-eval")
      _write_result_json(eval_dir, "00001_s1", "modelA")
      with open(os.path.join(eval_dir, "00002_bad.json"), "w") as f:
        f.write("not json {")
      with patch.object(multiverse_config, "RESULTS_DIR", td):
        df = generate_csv.generate_csv("corrupt-eval")
      # The unreadable file must stay VISIBLE as a skipped skeleton row —
      # silently dropping it would remove the sample from every denominator,
      # quietly inflating pass rates. It is a row of the model of the run,
      # which the readable result names.
      self.assertEqual(len(df), 2)
      df = df.set_index("sample_id")
      self.assertTrue(bool(df.loc["00002_bad", "modelA_skipped"]))
      self.assertIn(
          "unreadable result file",
          str(df.loc["00002_bad", "modelA_skip_reason"]),
      )
      self.assertFalse(bool(df.loc["00001_s1", "modelA_skipped"]))


class TestDblevelOutcomeDerivation(unittest.TestCase):
  """The dblevel outcome distinguishes three missing-value cases:
  - Stored outcome: use it as-is.
  - Rater text only: recompute the verdict from text.
  - Neither: return NaN and exclude the sample from the denominator."""

  def _generate(self, td):
    with patch.object(multiverse_config, "RESULTS_DIR", td):
      return generate_csv.generate_csv("eval")

  def test_three_cases_in_one_eval(self):
    import pandas as pd

    with tempfile.TemporaryDirectory() as td:
      eval_dir = os.path.join(td, "eval")
      # stored outcome wins, even over disagreeing text
      _write_result_json(
          eval_dir,
          "00001_stored",
          "m",
          verifier_dblevel_output_text="reasoning\nEvaluation: CORRECT_CHANGES",
          verifier_dblevel_verdict=False,
      )
      # no stored outcome: recompute from rater text
      _write_result_json(
          eval_dir,
          "00002_text_pass",
          "m",
          verifier_dblevel_output_text="reasoning\nEvaluation: CORRECT_CHANGES",
      )
      _write_result_json(
          eval_dir,
          "00003_text_fail",
          "m",
          verifier_dblevel_output_text=(
              "reasoning\nEvaluation: INCORRECT_CHANGES"
          ),
      )
      # inputs-only: never scored — must stay NaN, not False
      _write_result_json(eval_dir, "00004_unscored", "m")
      # rater error text instead of a verdict (e.g. a timeout message): NaN,
      # not a DB-state failure
      _write_result_json(
          eval_dir,
          "00005_error_text",
          "m",
          verifier_dblevel_output_text=(
              "ERROR: Database level evaluation timed out"
          ),
      )

      df = self._generate(td).set_index("sample_id")
      col = "m_verifier_dblevel_verdict"
      self.assertEqual(df.loc["00001_stored", col], False)
      self.assertEqual(df.loc["00002_text_pass", col], True)
      self.assertEqual(df.loc["00003_text_fail", col], False)
      self.assertTrue(pd.isna(df.loc["00004_unscored", col]))
      self.assertTrue(pd.isna(df.loc["00005_error_text", col]))

  def test_final_response_verifier_and_instruction_error_text_is_nan_not_false(
      self,
  ):
    import pandas as pd

    with tempfile.TemporaryDirectory() as td:
      eval_dir = os.path.join(td, "eval")
      _write_result_json(
          eval_dir,
          "00001_ok",
          "m",
          verifier_final_response_output_text='{"responses_are_same": true}',
          verifier_instruction_output_text=(
              "Evaluation: SATISFIES_ALL_EXPECTATIONS"
          ),
      )
      # rater error text in place of a verdict (e.g. verifier timeout):
      # must be excluded (NaN), not an explicit fail
      _write_result_json(
          eval_dir,
          "00002_err",
          "m",
          verifier_final_response_output_text=(
              "Gemini API call timed out after 240s for model x"
          ),
          verifier_instruction_output_text="LLM_API_ERROR",
      )

      df = self._generate(td).set_index("sample_id")
      self.assertEqual(
          df.loc["00001_ok", "m_verifier_final_response_verdict"], True
      )
      self.assertEqual(
          df.loc["00001_ok", "m_verifier_instruction_verdict"], True
      )
      self.assertTrue(
          pd.isna(df.loc["00002_err", "m_verifier_final_response_verdict"])
      )
      self.assertTrue(
          pd.isna(df.loc["00002_err", "m_verifier_instruction_verdict"])
      )


if __name__ == "__main__":
  unittest.main()


class TestMajorityVotingColumns(unittest.TestCase):
  """Vote-tally columns + stored-outcome-wins under majority voting."""

  def test_vote_tally_column_and_stored_outcome_wins(self):
    with tempfile.TemporaryDirectory() as td:
      eval_dir = os.path.join(td, "eval")
      os.makedirs(eval_dir)
      # Majority-voted result: stored outcome is the aggregated verdict; the
      # result text is ONE representative pass's rationale, so the stored
      # outcome must win over any re-parse of the text (here: instruction verifier text
      # deliberately unparseable, stored False must survive).
      _write_result_json(
          eval_dir,
          "00000_voted",
          "modelA",
          verifier_dblevel_output_text="rationale from pass 1",
          verifier_dblevel_verdict=True,
          verifier_instruction_output_text=(
              "free-form rationale, no verdict tag"
          ),
          verifier_instruction_verdict=False,
          verifier_votes=[
              {
                  "voter_id": 1,
                  "dblevel": {"output_text": "a", "verdict": True},
                  "instruction": {"output_text": "x", "verdict": False},
              },
              {
                  "voter_id": 2,
                  "dblevel": {"output_text": "b", "verdict": False},
                  "instruction": {"output_text": "y", "verdict": False},
              },
              {
                  "voter_id": 3,
                  "dblevel": {"output_text": "c", "verdict": True},
                  "instruction": {"output_text": "z", "verdict": False},
              },
          ],
      )
      # Result without a votes list: the tally column stays NaN.
      _write_result_json(
          eval_dir,
          "00001_no_votes",
          "modelA",
          verifier_dblevel_output_text="Evaluation: CORRECT_CHANGES",
      )
      # Votes-only result: all vote evidence exists without the scalar
      # result/outcome fields.
      _write_result_json(
          eval_dir,
          "00002_votes_only",
          "modelA",
          verifier_votes=[
              {
                  "voter_id": 1,
                  "dblevel": {"output_text": "a", "verdict": True},
                  "instruction": {"output_text": "x", "verdict": False},
              },
              {
                  "voter_id": 2,
                  "dblevel": {"output_text": "b", "verdict": True},
                  "instruction": {"output_text": "y", "verdict": False},
              },
              {
                  "voter_id": 3,
                  "dblevel": {"output_text": "c", "verdict": False},
                  "instruction": {"output_text": "z", "verdict": False},
              },
          ],
      )
      with patch.object(multiverse_config, "RESULTS_DIR", td):
        df = generate_csv.generate_csv("eval")

    voted = df[df["sample_id"] == "00000_voted"].iloc[0]
    no_votes = df[df["sample_id"] == "00001_no_votes"].iloc[0]
    votes_only = df[df["sample_id"] == "00002_votes_only"].iloc[0]

    self.assertEqual(voted["modelA_verifier_dblevel_votes"], "2/3")
    self.assertEqual(voted["modelA_verifier_instruction_votes"], "3/3")
    self.assertEqual(voted["modelA_verifier_dblevel_verdict"], True)
    # Stored instruction verifier outcome wins although the representative text has no
    # parseable verdict (a re-parse of the text would give NaN).
    self.assertEqual(voted["modelA_verifier_instruction_verdict"], False)

    # Row without votes: outcome recomputed from text, tally absent.
    self.assertEqual(no_votes["modelA_verifier_dblevel_verdict"], True)
    self.assertTrue(pd.isna(no_votes["modelA_verifier_dblevel_votes"]))

    self.assertEqual(votes_only["modelA_verifier_dblevel_verdict"], True)
    self.assertEqual(votes_only["modelA_verifier_instruction_verdict"], False)
    self.assertEqual(votes_only["modelA_verifier_dblevel_votes"], "2/3")
    self.assertEqual(votes_only["modelA_verifier_instruction_votes"], "3/3")
