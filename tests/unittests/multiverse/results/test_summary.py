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

"""Tests for summarize_results — prints a stats table from a result CSV."""

from contextlib import redirect_stdout
import io
import os
import sys
import tempfile
import unittest

from multiverse.results import summary as sr


class TestPrintHeader(unittest.TestCase):

  def test_prints_title(self):
    buf = io.StringIO()
    with redirect_stdout(buf):
      sr.print_header("MY-EVAL")
    output = buf.getvalue()
    self.assertIn("MY-EVAL", output)
    # has decorative band
    self.assertIn("=", output)


class TestPrintMetric(unittest.TestCase):

  def test_zero_total_renders_na(self):
    buf = io.StringIO()
    with redirect_stdout(buf):
      sr.print_metric("Trace", 0, 0)
    self.assertIn("N/A", buf.getvalue())

  def test_high_pct_green(self):
    buf = io.StringIO()
    with redirect_stdout(buf):
      sr.print_metric("Trace", 9, 10)
    out = buf.getvalue()
    self.assertIn("9/10", out)
    self.assertIn("90", out)  # 90.0%

  def test_low_pct(self):
    buf = io.StringIO()
    with redirect_stdout(buf):
      sr.print_metric("Trace", 2, 10)
    out = buf.getvalue()
    self.assertIn("2/10", out)
    self.assertIn("20", out)


class TestPrintModelStats(unittest.TestCase):

  def test_prints_overall_pass(self):
    buf = io.StringIO()
    stats = {
        "total": 10,
        "skipped": 1,
        "total_with_skipped": 11,
        "overall_pass": 7,
        "assertion": {"count": 9, "total": 10},
        "dblevel": {"count": 8, "total": 10},
        "final_response": {"count": 5, "total": 10},
        "instruction": {"count": 0, "total": 0},
    }
    with redirect_stdout(buf):
      sr.print_model_stats("gpt-4.1", stats)
    out = buf.getvalue()
    self.assertIn("gpt-4.1", out)
    self.assertIn("Pass Rate", out)
    self.assertIn("7/10", out)

  def test_includes_skipped_when_present(self):
    buf = io.StringIO()
    stats = {
        "total": 9,
        "skipped": 2,
        "total_with_skipped": 11,
        "overall_pass": 5,
    }
    with redirect_stdout(buf):
      sr.print_model_stats("gemini", stats)
    self.assertIn("Skipped", buf.getvalue())


def _write_csv(tmp, header, rows):
  path = os.path.join(tmp, "result.csv")
  with open(path, "w") as f:
    f.write(",".join(header) + "\n")
    for r in rows:
      f.write(",".join(str(c) for c in r) + "\n")
  return path


class TestSummarizeResultsFromCsv(unittest.TestCase):

  def test_missing_csv_exits(self):
    with self.assertRaises(SystemExit):
      sr.summarize_results_from_csv("/no/such.csv")

  def test_csv_without_known_columns_returns_quietly(self):
    """When no metric columns are present, prints a warning and returns."""
    with tempfile.TemporaryDirectory() as td:
      path = _write_csv(td, ["sample_id", "query"], [["s1", "q1"]])
      buf = io.StringIO()
      with redirect_stdout(buf):
        sr.summarize_results_from_csv(path)
      self.assertIn("No relevant model metrics", buf.getvalue())

  def test_single_model_overall_pass_computed(self):
    """Strict metrics True + optional True → overall pass."""
    with tempfile.TemporaryDirectory() as td:
      headers = [
          "sample_id",
          "model_a_skipped",
          "model_a_final_assertion_verdict",
          "model_a_verifier_dblevel_verdict",
          "model_a_verifier_final_response_verdict",
          "model_a_verifier_instruction_verdict",
      ]
      rows = [
          # both strict true + optionals true → pass
          ["s1", "False", "True", "True", "True", "True"],
          # strict false → fail
          ["s2", "False", "False", "True", "True", "True"],
          # skipped → excluded from denominator
          ["s3", "True", "False", "False", "False", "False"],
      ]
      path = _write_csv(td, headers, rows)
      buf = io.StringIO()
      with redirect_stdout(buf):
        sr.summarize_results_from_csv(path)
      out = buf.getvalue()
      # Overall pass should be 1/2 (excluding the skipped row)
      self.assertIn("1/2", out)
      # Skipped count
      self.assertIn("1/3", out)

  def test_all_skipped_model_is_reported_without_score_denominator(self):
    """A condition that died before scoring still appears as N/N skipped,
    without fabricating a 0/N model pass rate."""
    with tempfile.TemporaryDirectory() as td:
      path = _write_csv(
          td,
          ["sample_id", "gemini_opencode_skipped"],
          [
              ["s1", "True"],
              ["s2", "True"],
              ["s3", "True"],
          ],
      )
      buf = io.StringIO()
      with redirect_stdout(buf):
        sr.summarize_results_from_csv(path)
      out = buf.getvalue()

    self.assertIn("Model:", out)
    self.assertIn("gemini_opencode", out)
    self.assertIn("3/3", out)
    self.assertNotIn("No relevant model metrics", out)
    self.assertIn("Pass Rate", out)
    self.assertIn("N/A (No samples)", out)
    self.assertIn("Scored / Attempted", out)
    self.assertIn("0/3", out)

  def test_partial_model_rows_are_not_counted_as_attempts(self):
    """A row belonging only to another model is absent, not unresolved."""
    with tempfile.TemporaryDirectory() as td:
      path = _write_csv(
          td,
          [
              "sample_id",
              "a_skipped",
              "a_final_assertion_verdict",
              "a_verifier_dblevel_verdict",
              "b_skipped",
              "b_final_assertion_verdict",
              "b_verifier_dblevel_verdict",
          ],
          [
              ["s1", "False", "True", "True", "", "", ""],
              ["s2", "", "", "", "False", "True", "True"],
          ],
      )
      buf = io.StringIO()
      with redirect_stdout(buf):
        sr.summarize_results_from_csv(path)
      out = buf.getvalue()
    self.assertEqual(out.count("Scored / Attempted"), 2)
    self.assertGreaterEqual(out.count("1/1"), 2)

  def test_prefix_collision_does_not_invent_phantom_attempts(self):
    """claude_sonnet_5 is a literal prefix of claude_sonnet_5_5 (as are many
    other model-id pairs, e.g. claude/claude_sonnet_5). A row populated only
    for the longer name must not count as an attempt by the shorter one.
    """
    with tempfile.TemporaryDirectory() as td:
      path = _write_csv(
          td,
          [
              "sample_id",
              "claude_sonnet_5_skipped",
              "claude_sonnet_5_final_assertion_verdict",
              "claude_sonnet_5_verifier_dblevel_verdict",
              "claude_sonnet_5_5_skipped",
              "claude_sonnet_5_5_final_assertion_verdict",
              "claude_sonnet_5_5_verifier_dblevel_verdict",
          ],
          [
              # claude_sonnet_5 attempted and passed; the longer name's
              # columns are empty for this row.
              ["s1", "False", "True", "True", "", "", ""],
              # claude_sonnet_5_5 attempted and passed; claude_sonnet_5 has
              # no columns populated here at all.
              ["s2", "", "", "", "False", "True", "True"],
          ],
      )
      buf = io.StringIO()
      with redirect_stdout(buf):
        sr.summarize_results_from_csv(path)
      out = buf.getvalue()

    self.assertIn("claude_sonnet_5", out)
    self.assertIn("claude_sonnet_5_5", out)
    # Each model has exactly one attempt, not two: s2's columns for the
    # longer name must not also count toward the shorter name's
    # "Scored / Attempted" denominator, which would read 1/2 with a phantom
    # "Unscored (rerun to rate)" row for claude_sonnet_5.
    attempted_lines = [
        line for line in out.splitlines() if "Scored / Attempted" in line
    ]
    self.assertEqual(len(attempted_lines), 2)
    for line in attempted_lines:
      self.assertIn("1/1", line)
    self.assertNotIn("Unscored (rerun to rate)", out)

  def test_status_distinguishes_missing_applicable_from_not_applicable(self):
    """Missing optional outcomes are neutral only when explicitly N/A."""
    with tempfile.TemporaryDirectory() as td:
      headers = [
          "sample_id",
          "m_skipped",
          "m_final_assertion_verdict",
          "m_verifier_dblevel_verdict",
          "m_verifier_dblevel_status",
          "m_verifier_final_response_status",
          "m_verifier_instruction_status",
          "m_verifier_instruction_verdict",
      ]
      rows = [
          [
              "s1",
              "False",
              "True",
              "True",
              "scored",
              "not_applicable",
              "not_applicable",
              "",
          ],
          # Instruction verifier applicable, but no verdict.
          [
              "s2",
              "False",
              "True",
              "True",
              "scored",
              "not_applicable",
              "scored",
              "",
          ],
          # An explicit rater error is unresolved too.
          [
              "s3",
              "False",
              "True",
              "True",
              "scored",
              "not_applicable",
              "error",
              "",
          ],
      ]
      path = _write_csv(td, headers, rows)
      buf = io.StringIO()
      with redirect_stdout(buf):
        sr.summarize_results_from_csv(path)
      out = buf.getvalue()

    self.assertIn("Pass Rate", out)
    self.assertIn("1/1", out)
    self.assertIn("Scored / Attempted", out)
    self.assertIn("1/3", out)
    self.assertIn("Pass Yield (attempted)", out)
    self.assertIn("Unscored (rerun to rate)", out)
    self.assertIn("2/3", out)


class TestMain(unittest.TestCase):

  def test_main_invokes_summarize(self):
    with tempfile.TemporaryDirectory() as td:
      path = _write_csv(td, ["sample_id"], [["s1"]])
      with unittest.mock.patch.object(sys, "argv", ["summarize_results", path]):
        buf = io.StringIO()
        with redirect_stdout(buf):
          sr.main()
      self.assertIn("No relevant model metrics", buf.getvalue())


import unittest.mock  # noqa: E402 (used in TestMain only)

if __name__ == "__main__":
  unittest.main()


class TestUnscoredExcludedFromOverall(unittest.TestCase):
  """Exclude unscored samples from the overall denominator.
  Pending verdicts and rater failures have their own count and must not
  be counted as model failures."""

  def _csv(self, tmpdir, rows):
    import pandas as pd

    path = os.path.join(tmpdir, "result_summary.csv")
    pd.DataFrame(rows).to_csv(path, index=False)
    return path

  def test_unscored_row_not_a_failure(self):
    from contextlib import redirect_stdout
    import io
    import tempfile

    from multiverse.results.summary import summarize_results_from_csv

    with tempfile.TemporaryDirectory() as td:
      path = self._csv(
          td,
          [
              {  # scored pass
                  "sample_id": "s1",
                  "m_skipped": False,
                  "m_final_assertion_verdict": True,
                  "m_verifier_dblevel_verdict": True,
              },
              {  # scored fail
                  "sample_id": "s2",
                  "m_skipped": False,
                  "m_final_assertion_verdict": False,
                  "m_verifier_dblevel_verdict": True,
              },
              {  # UNSCORED: no verdicts at all
                  "sample_id": "s3",
                  "m_skipped": False,
                  "m_final_assertion_verdict": None,
                  "m_verifier_dblevel_verdict": None,
              },
              {  # skipped
                  "sample_id": "s4",
                  "m_skipped": True,
                  "m_final_assertion_verdict": None,
                  "m_verifier_dblevel_verdict": None,
              },
          ],
      )
      buf = io.StringIO()
      with redirect_stdout(buf):
        summarize_results_from_csv(path)
      out = buf.getvalue()
    # Overall over SCORED only: 1 pass of 2 scored (not of 3 evaluated).
    self.assertIn("1/2", out)
    self.assertIn("Unscored (rerun to rate)", out)
    # The separately-labelled yield includes every attempted row, including
    # skipped and unresolved cases, so denominator shrinkage stays visible.
    self.assertIn("Pass Yield (attempted)", out)
    self.assertIn("1/4", out)
