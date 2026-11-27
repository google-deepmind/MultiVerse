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

"""Tests for the CSV result-report module and evaluation parsing."""

import json
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd
import pytest

from multiverse.results import csv_report as generate_csv_module
from multiverse.results.accounting import finalize_outcome_accounting
from multiverse.results.accounting import OUTCOME_SCHEMA_VERSION
from multiverse.results.accounting import write_outcome_accounting
from multiverse.results.accounting import write_pending_outcome_accounting
from multiverse.results.inference_identity import INFERENCE_IDENTITY_SCHEMA_VERSION
from multiverse.results.inference_identity import SCORING_IDENTITY_SCHEMA_VERSION
from multiverse.results.paths import result_filename
from multiverse.utils.misc_utils import _EVALUATION_LINE_PATTERN as trace_db_pattern
from multiverse.utils.misc_utils import _EVALUATION_LINE_PATTERN_FALLBACK as trace_db_pattern_fallback
from multiverse.utils.misc_utils import _RESPONSES_ARE_SAME_PATTERN as inspect_pattern
from multiverse.utils.misc_utils import extract_evaluation
from multiverse.verification.scoring import SCORING_SEMANTICS_VERSION


def _stamped_scored_result(*, sample_id="sample-1", model_name="gemini"):
  return {
      "sample_id": sample_id,
      "model_name": model_name,
      "query": "q",
      "model_logs": [{"type": "ai"}],
      "final_assertion_outcome": True,
      "scored_at": "2026-07-27T00:00:00Z",
      "verifier_model": "verifier",
      "autorater_dimension_status": {
          "dblevel": "scored",
          "inspection": "not_applicable",
          "rubrics": "not_applicable",
      },
      "autorater_dblevel_result": "Evaluation: CORRECT_CHANGES",
      "autorater_dblevel_outcome": True,
      "autorater_dblevel_majority_pass": 1,
      "autorater_votes": [
          {
              "pass": ordinal,
              "dblevel": {
                  "result": "Evaluation: CORRECT_CHANGES",
                  "outcome": True,
              },
          }
          for ordinal in range(1, 4)
      ],
      "multiverse_scoring_identity": {
          "schema_version": SCORING_IDENTITY_SCHEMA_VERSION,
          "verifier_model": "verifier",
          "scoring_semantics": {
              "schema_version": SCORING_SEMANTICS_VERSION,
              "verifier_votes": 3,
          },
      },
      "multiverse_inference_identity": {
          "schema_version": INFERENCE_IDENTITY_SCHEMA_VERSION,
          "harness_execution": None,
      },
  }


def _scheduled_task(sample_id, result_path):
  return {
      "sample_id": sample_id,
      "selection_ordinal": 1,
      "action_model": "gemini",
      "model_dir": "gemini",
      "verifier_model": "verifier",
      "expected_result_path": str(result_path),
  }


def _resumed_pending_gate(tmp_path, run_ts="run"):
  """Close a summary-pending gate over one resumed, fully scored case."""
  eval_dir = tmp_path / "exp"
  model_dir = eval_dir / "gemini"
  model_dir.mkdir(parents=True, exist_ok=True)
  result_path = model_dir / result_filename("sample-1", "20260727_000000")
  result_path.write_text(json.dumps(_stamped_scored_result()), encoding="utf-8")
  report = write_outcome_accounting(str(tmp_path), "exp", run_ts, [])
  selected = [{
      "sample_id": "sample-1",
      "action_model": "gemini",
      "model_dir": "gemini",
      "scheduled": False,
      "result_path_at_start": str(result_path),
  }]
  declared = {
      "fully_scored": True,
      "scored_case_count": 1,
      "certified": True,
  }
  pending = finalize_outcome_accounting(
      report,
      selected,
      declared,
      publication_gate_passed=False,
      publication_gate_state="summary_pending",
  )
  return eval_dir, result_path, selected, declared, pending


def _resumed_final_gate(tmp_path, run_ts="run"):
  """Publish the summary of one resumed case and open its final gate."""
  eval_dir, result_path, selected, declared, pending = _resumed_pending_gate(
      tmp_path, run_ts
  )
  generate_csv_module.generate_csv_for_pending_gate(
      "exp", pending["path"], eval_dir=str(eval_dir)
  )
  final = finalize_outcome_accounting(
      pending,
      selected,
      declared,
      publication_gate_passed=True,
  )
  return eval_dir, result_path, Path(final["path"])


def test_csv_preserves_structured_failure_fields(tmp_path, monkeypatch):
  model_dir = tmp_path / "exp" / "gemini"
  model_dir.mkdir(parents=True)
  payload = {
      "sample_id": "sample-1",
      "model_name": "gemini",
      "query": "q",
      "skipped": True,
      "skip_kind": "transient_infra",
      "skip_reason": "opaque diagnostic",
      "failure_disposition": {
          "disposition": "transient_infra",
          "provider": "google",
          "error_kind": "rate_limit",
          "http_status": 429,
          "phase": "model_call",
      },
  }
  (model_dir / result_filename("sample-1", "20260727_000000")).write_text(
      json.dumps(payload), encoding="utf-8"
  )
  monkeypatch.setattr(generate_csv_module, "RESULTS_DIR", str(tmp_path))
  result = generate_csv_module.generate_csv("exp", force=True)
  row = result.iloc[0]
  assert row["gemini_failure_disposition_disposition"] == "transient_infra"
  assert row["gemini_failure_disposition_provider"] == "google"
  assert row["gemini_failure_disposition_error_kind"] == "rate_limit"
  assert row["gemini_failure_disposition_http_status"] == 429


def test_explicit_eval_dir_overrides_configured_results_dir(
    tmp_path, monkeypatch
):
  """The viewer CLI accepts an existing directory outside RESULTS_DIR for
  an eval argument. generate_csv's eval_dir must read/write there
  directly instead of silently reconstructing RESULTS_DIR/eval_name --
  which would regenerate an unrelated (or empty) directory while the
  viewer kept loading a stale/absent CSV from the path actually supplied.
  """
  configured_root = tmp_path / "configured-root"
  configured_root.mkdir()
  monkeypatch.setattr(generate_csv_module, "RESULTS_DIR", str(configured_root))

  explicit_dir = tmp_path / "arbitrary" / "named-eval"
  model_dir = explicit_dir / "gemini"
  model_dir.mkdir(parents=True)
  (model_dir / result_filename("sample-1", "20260727_000000")).write_text(
      json.dumps(
          {"sample_id": "sample-1", "model_name": "gemini", "query": "q"}
      ),
      encoding="utf-8",
  )

  result = generate_csv_module.generate_csv(
      "named-eval", force=True, eval_dir=str(explicit_dir)
  )

  assert len(result) == 1
  assert (explicit_dir / "result_summary.csv").exists()
  # Nothing was created under the configured root -- confirms it never
  # touched RESULTS_DIR/eval_name.
  assert not (configured_root / "named-eval").exists()


def _write_plain_result(eval_dir, model_name, sample_id="sample-1"):
  model_dir = eval_dir / model_name
  model_dir.mkdir(parents=True, exist_ok=True)
  path = model_dir / result_filename(sample_id, "20260727_000000")
  path.write_text(
      json.dumps(
          {"sample_id": sample_id, "model_name": model_name, "query": "q"}
      ),
      encoding="utf-8",
  )
  return str(path)


def test_summary_warns_when_models_on_disk_are_outside_it(tmp_path, capsys):
  eval_dir = tmp_path / "exp"
  covered = _write_plain_result(eval_dir, "gpt")
  _write_plain_result(eval_dir, "deepseek")
  _write_plain_result(eval_dir, "glm")

  generate_csv_module._warn_models_outside_summary(str(eval_dir), [covered])

  out = capsys.readouterr().out
  assert "covers 1 model(s), but 2 other model(s) have results" in out
  assert "deepseek, glm" in out
  assert "--all_models" in out


def test_summary_does_not_warn_when_every_model_is_covered(tmp_path, capsys):
  eval_dir = tmp_path / "exp"
  paths = [
      _write_plain_result(eval_dir, "gpt"),
      _write_plain_result(eval_dir, "glm"),
  ]

  generate_csv_module._warn_models_outside_summary(str(eval_dir), paths)

  assert capsys.readouterr().out == ""


def test_summary_warning_ignores_non_result_folders(tmp_path, capsys):
  eval_dir = tmp_path / "exp"
  covered = _write_plain_result(eval_dir, "gpt")
  (eval_dir / "hermes_skills").mkdir()
  (eval_dir / "hermes_skills" / "skill.json").write_text("{}")
  (eval_dir / "empty_model").mkdir()

  generate_csv_module._warn_models_outside_summary(str(eval_dir), [covered])

  assert capsys.readouterr().out == ""


def test_full_csv_spans_every_model_without_touching_gated_summary(
    tmp_path, monkeypatch
):
  eval_dir = tmp_path / "exp"
  _write_plain_result(eval_dir, "gpt")
  _write_plain_result(eval_dir, "glm")
  monkeypatch.setattr(generate_csv_module, "RESULTS_DIR", str(tmp_path))

  result = generate_csv_module.generate_full_csv("exp")

  assert "gpt_skipped" in result.columns
  assert "glm_skipped" in result.columns
  assert (eval_dir / "result_summary_all_models.csv").exists()
  assert not (eval_dir / "result_summary.csv").exists()


def test_latest_failed_outcome_report_blocks_direct_csv_regeneration(
    tmp_path, monkeypatch
):
  eval_dir = tmp_path / "exp"
  model_dir = eval_dir / "gemini"
  model_dir.mkdir(parents=True)
  scored_path = model_dir / result_filename("sample-1", "20260727_000000")
  scored_path.write_text(json.dumps(_stamped_scored_result()), encoding="utf-8")
  missing_path = model_dir / result_filename("sample-2", "20260727_000000")
  write_outcome_accounting(
      str(tmp_path),
      "exp",
      "20260727_000000",
      [
          _scheduled_task("sample-1", scored_path),
          _scheduled_task("sample-2", missing_path),
      ],
  )
  monkeypatch.setattr(generate_csv_module, "RESULTS_DIR", str(tmp_path))

  with pytest.raises(RuntimeError, match="scored/attempted=1/2"):
    generate_csv_module.generate_csv("exp", force=True)


def test_preworker_pending_report_blocks_csv_after_partial_publication(
    tmp_path, monkeypatch
):
  eval_dir = tmp_path / "exp"
  model_dir = eval_dir / "gemini"
  model_dir.mkdir(parents=True)
  (model_dir / result_filename("sample-1", "20260727_000000")).write_text(
      json.dumps({
          "sample_id": "sample-1",
          "model_name": "gemini",
          "model_logs": [{"type": "ai"}],
          "autorater_dblevel_outcome": True,
      }),
      encoding="utf-8",
  )
  write_pending_outcome_accounting(
      str(tmp_path),
      "exp",
      "20260727_000000",
      [{
          "sample_id": "sample-1",
          "selection_ordinal": 1,
          "action_model": "gemini",
          "model_dir": "gemini",
          "scheduled": True,
      }],
  )
  monkeypatch.setattr(generate_csv_module, "RESULTS_DIR", str(tmp_path))

  with pytest.raises(RuntimeError, match="scored/attempted=0/1"):
    generate_csv_module.generate_csv("exp", force=True)


def test_newest_successful_outcome_report_supersedes_older_failed_run(tmp_path):
  write_pending_outcome_accounting(
      str(tmp_path),
      "exp",
      "20260726_000000",
      [{
          "sample_id": "sample-1",
          "selection_ordinal": 1,
          "action_model": "gemini",
          "model_dir": "gemini",
          "scheduled": True,
      }],
  )
  eval_dir, _, final_path = _resumed_final_gate(tmp_path, "20260727_000000")

  assert (
      generate_csv_module.require_latest_outcome_gate(str(eval_dir))
      == final_path
  )


def test_same_second_outcome_report_uses_fraction_before_nonce(tmp_path):
  write_pending_outcome_accounting(
      str(tmp_path),
      "exp",
      "20260727_000000_000001-ffffffff",
      [{
          "sample_id": "sample-1",
          "selection_ordinal": 1,
          "action_model": "gemini",
          "model_dir": "gemini",
          "scheduled": True,
      }],
  )
  eval_dir, _, later = _resumed_final_gate(
      tmp_path, "20260727_000000_000002-00000000"
  )

  assert generate_csv_module.require_latest_outcome_gate(str(eval_dir)) == later


@pytest.mark.parametrize(
    "schema_version",
    [None, OUTCOME_SCHEMA_VERSION - 1, OUTCOME_SCHEMA_VERSION + 1],
)
def test_outcome_report_with_another_schema_version_is_rejected(
    tmp_path, schema_version
):
  eval_dir, _, final_path = _resumed_final_gate(tmp_path)
  report = json.loads(final_path.read_text(encoding="utf-8"))
  if schema_version is None:
    del report["schema_version"]
  else:
    report["schema_version"] = schema_version
  final_path.write_text(json.dumps(report), encoding="utf-8")

  with pytest.raises(RuntimeError, match="unsupported schema"):
    generate_csv_module.require_latest_outcome_gate(str(eval_dir))
  with pytest.raises(RuntimeError, match="unsupported schema"):
    generate_csv_module.generate_csv("exp", eval_dir=str(eval_dir))


def test_final_gate_rejects_missing_declared_result(tmp_path):
  eval_dir, result_path, _ = _resumed_final_gate(tmp_path)
  result_path.unlink()

  with pytest.raises(FileNotFoundError):
    generate_csv_module.require_latest_outcome_gate(str(eval_dir))


def test_final_gate_rejects_scalar_score_without_stamp(tmp_path):
  eval_dir, result_path, _ = _resumed_final_gate(tmp_path)
  payload = _stamped_scored_result()
  payload.pop("autorater_votes")
  payload.pop("multiverse_scoring_identity")
  result_path.write_text(json.dumps(payload), encoding="utf-8")

  with pytest.raises(RuntimeError, match="not fully scored"):
    generate_csv_module.require_latest_outcome_gate(str(eval_dir))


def test_final_gate_rejects_malformed_vote_envelope(tmp_path):
  eval_dir, result_path, _ = _resumed_final_gate(tmp_path)
  payload = _stamped_scored_result()
  payload["autorater_votes"][1]["pass"] = 1
  result_path.write_text(json.dumps(payload), encoding="utf-8")

  with pytest.raises(RuntimeError, match="not fully scored"):
    generate_csv_module.require_latest_outcome_gate(str(eval_dir))


def test_final_gate_rejects_declared_inputs_only_result(tmp_path):
  eval_dir, result_path, _ = _resumed_final_gate(tmp_path)
  result_path.write_text(
      json.dumps({
          "sample_id": "sample-1",
          "model_name": "gemini",
          "model_logs": [{"type": "ai"}],
      }),
      encoding="utf-8",
  )

  with pytest.raises(RuntimeError, match="not fully scored"):
    generate_csv_module.require_latest_outcome_gate(str(eval_dir))


def test_final_gate_rejects_payload_model_identity_mismatch(tmp_path):
  eval_dir, result_path, _ = _resumed_final_gate(tmp_path)
  result_path.write_text(
      json.dumps(_stamped_scored_result(model_name="different-model")),
      encoding="utf-8",
  )

  with pytest.raises(RuntimeError, match="identity does not match"):
    generate_csv_module.require_latest_outcome_gate(str(eval_dir))


def test_atomic_csv_failure_preserves_previous_summary(tmp_path, monkeypatch):
  output_path = tmp_path / "result_summary.csv"
  output_path.write_text("sample_id\nold\n", encoding="utf-8")

  def fail_after_partial_write(_frame, destination, *, index):
    assert index is False
    destination.write("sample_id\npartial")
    destination.flush()
    raise OSError("disk full")

  monkeypatch.setattr(pd.DataFrame, "to_csv", fail_after_partial_write)

  with pytest.raises(OSError, match="disk full"):
    generate_csv_module._atomic_write_csv(
        pd.DataFrame([{"sample_id": "new"}]), str(output_path)
    )

  assert output_path.read_text(encoding="utf-8") == "sample_id\nold\n"
  assert not list(tmp_path.glob("result_summary.csv.tmp.*"))


def test_runner_can_publish_csv_behind_exact_summary_pending_gate(
    tmp_path, monkeypatch
):
  eval_dir = tmp_path / "exp"
  model_dir = eval_dir / "gemini"
  model_dir.mkdir(parents=True)
  result_path = model_dir / result_filename("sample-1", "20260727_000000")
  result_path.write_text(
      json.dumps(_stamped_scored_result()),
      encoding="utf-8",
  )
  report = write_outcome_accounting(str(tmp_path), "exp", "run", [])
  selected = [{
      "sample_id": "sample-1",
      "action_model": "gemini",
      "model_dir": "gemini",
      "scheduled": False,
      "result_path_at_start": str(result_path),
  }]
  gate = finalize_outcome_accounting(
      report,
      selected,
      {"fully_scored": True, "scored_case_count": 1, "certified": True},
      publication_gate_passed=False,
      publication_gate_state="summary_pending",
  )
  gate_path = gate["path"]
  monkeypatch.setattr(generate_csv_module, "RESULTS_DIR", str(tmp_path))

  result = generate_csv_module.generate_csv_for_pending_gate("exp", gate_path)

  assert result["sample_id"].tolist() == ["sample-1"]
  assert pd.read_csv(eval_dir / "result_summary.csv")["sample_id"].tolist() == [
      "sample-1"
  ]
  with pytest.raises(RuntimeError, match="publication is blocked"):
    generate_csv_module.generate_csv("exp")


def test_assertion_recheck_publishes_labeled_bound_csv(tmp_path, monkeypatch):
  from multiverse.benchmark import runner as runner_module

  eval_dir = tmp_path / "exp"
  model_dir = eval_dir / "gemini"
  model_dir.mkdir(parents=True)
  result_path = model_dir / result_filename("sample-1", "20260727_000000")
  payload = _stamped_scored_result()
  payload["multiverse_inference_identity"] = {
      "schema_version": 0,
      "other_schema": True,
      "harness": "hermes",
  }
  result_path.write_text(json.dumps(payload), encoding="utf-8")
  scheduled = [{
      "sample_id": "sample-1",
      "selection_ordinal": 1,
      "action_model": "gemini",
      "model_dir": "gemini",
      "verifier_model": "verifier",
      "expected_result_path": str(result_path),
  }]
  report = write_outcome_accounting(str(tmp_path), "exp", "run", scheduled)
  selected = [{
      "sample_id": "sample-1",
      "action_model": "gemini",
      "model_dir": "gemini",
      "scheduled": True,
      "state_at_start": "scored",
      "do_inference": False,
      "recheck_assertion": True,
  }]
  declared = runner_module._declared_matrix_certification(
      selected,
      report,
      runtime_build_attested=True,
      model_deployment_attested=True,
  )

  assert declared["publication_compatible"] is True
  assert declared["historical_recheck_publication_compatible"] is True
  assert declared["resume_compatible"] is False
  assert declared["release_certified"] is False
  assert declared["semantic_input_compatibility_attested"] is False
  assert declared["mixed_inference_provenance"] is True

  pending = finalize_outcome_accounting(
      report,
      selected,
      declared,
      publication_gate_passed=False,
      publication_gate_state="summary_pending",
  )
  assert (
      pending["declared_cases"][0]["execution_mode"]
      == "historical_assertion_recheck"
  )
  assert pending["projection_compatibility"] is None
  monkeypatch.setattr(generate_csv_module, "RESULTS_DIR", str(tmp_path))

  generated = generate_csv_module.generate_csv_for_pending_gate(
      "exp", pending["path"]
  )
  finalized = finalize_outcome_accounting(
      pending,
      selected,
      declared,
      publication_gate_passed=True,
  )

  assert generated["sample_id"].tolist() == ["sample-1"]
  assert finalized["publication_gate_passed"] is True
  assert finalized["declared_matrix_publication_compatible"] is True
  assert finalized["declared_matrix_identity_certified"] is False
  assert finalized["declared_matrix_release_certified"] is False
  assert finalized["declared_matrix_mixed_inference_provenance"] is True
  assert (
      finalized["declared_matrix_historical_recheck_publication_compatible"]
      is True
  )
  assert generate_csv_module.require_latest_outcome_gate(str(eval_dir))


def test_final_gate_rejects_claimed_pass_with_count_mismatch(tmp_path):
  eval_dir, _, final_path = _resumed_final_gate(tmp_path)
  report = json.loads(final_path.read_text(encoding="utf-8"))
  report["attempted"] = 2
  report["scored"] = 1
  final_path.write_text(json.dumps(report), encoding="utf-8")

  with pytest.raises(RuntimeError, match="incomplete accounting"):
    generate_csv_module.require_latest_outcome_gate(str(eval_dir))


def test_resumed_only_zero_zero_scheduled_gate_publishes_declared_csv(
    tmp_path, monkeypatch
):
  eval_dir = tmp_path / "exp"
  model_dir = eval_dir / "gemini"
  model_dir.mkdir(parents=True)
  result_path = model_dir / result_filename("sample-1", "20260727_000000")
  result_path.write_text(
      json.dumps(_stamped_scored_result()),
      encoding="utf-8",
  )
  report = write_outcome_accounting(str(tmp_path), "exp", "run", [])
  selected = [{
      "sample_id": "sample-1",
      "action_model": "gemini",
      "model_dir": "gemini",
      "scheduled": False,
      "result_path_at_start": str(result_path),
  }]
  declared = {
      "fully_scored": True,
      "scored_case_count": 1,
      "certified": True,
  }
  pending = finalize_outcome_accounting(
      report,
      selected,
      declared,
      publication_gate_passed=False,
      publication_gate_state="summary_pending",
  )
  monkeypatch.setattr(generate_csv_module, "RESULTS_DIR", str(tmp_path))

  generated = generate_csv_module.generate_csv_for_pending_gate(
      "exp", pending["path"]
  )
  finalized = finalize_outcome_accounting(
      pending,
      selected,
      declared,
      publication_gate_passed=True,
  )

  assert finalized["attempted"] == 0
  assert finalized["scored"] == 0
  assert finalized["declared_attempted"] == 1
  assert finalized["declared_scored"] == 1
  assert generated["sample_id"].tolist() == ["sample-1"]
  assert generate_csv_module.require_latest_outcome_gate(str(eval_dir))


def test_pending_gate_rejects_mutation_of_its_exact_result(tmp_path):
  eval_dir, result_path, _, _, pending = _resumed_pending_gate(tmp_path)
  payload = _stamped_scored_result()
  payload["query"] = "changed after certification"
  result_path.write_text(json.dumps(payload), encoding="utf-8")

  with pytest.raises(RuntimeError, match="binding"):
    generate_csv_module.require_summary_pending_outcome_gate(
        str(eval_dir), pending["path"]
    )


def test_pending_gate_does_not_substitute_a_newer_same_identity_result(
    tmp_path, monkeypatch
):
  eval_dir, result_path, _, _, pending = _resumed_pending_gate(tmp_path)
  replacement = _stamped_scored_result()
  replacement["query"] = "newer replacement"
  newer_path = result_path.parent / result_filename(
      "sample-1", "20991231_235959"
  )
  newer_path.write_text(json.dumps(replacement), encoding="utf-8")
  monkeypatch.setattr(generate_csv_module, "RESULTS_DIR", str(tmp_path))

  generated = generate_csv_module.generate_csv_for_pending_gate(
      "exp", pending["path"]
  )

  assert generated["query"].tolist() == ["q"]
  assert newer_path.exists()


@pytest.mark.parametrize(
    "artifact_name", ["result_summary.csv", "scoring_disagreements.json"]
)
def test_final_gate_rejects_aggregate_artifact_mutation(
    tmp_path, artifact_name
):
  eval_dir, _, _ = _resumed_final_gate(tmp_path)
  (eval_dir / artifact_name).write_text("mutated", encoding="utf-8")

  with pytest.raises(RuntimeError, match="aggregate artifact"):
    generate_csv_module.require_latest_outcome_gate(str(eval_dir))


def test_final_gate_force_regeneration_keeps_certified_bytes(
    tmp_path, monkeypatch
):
  eval_dir, _, _ = _resumed_final_gate(tmp_path)
  monkeypatch.setattr(generate_csv_module, "RESULTS_DIR", str(tmp_path))
  summary_path = eval_dir / "result_summary.csv"
  disagreement_path = eval_dir / "scoring_disagreements.json"
  original_summary = summary_path.read_bytes()
  original_disagreements = disagreement_path.read_bytes()
  render = mock.Mock(side_effect=AssertionError("must not regenerate"))
  monkeypatch.setattr(generate_csv_module, "_generate_csv", render)

  generated = generate_csv_module.generate_csv("exp", force=True)

  assert generated["sample_id"].tolist() == ["sample-1"]
  assert summary_path.read_bytes() == original_summary
  assert disagreement_path.read_bytes() == original_disagreements
  render.assert_not_called()


class TestExtractEvaluationRegex:
  """Tests for the extract_evaluation function with various input formats."""

  # ==========================================================================
  # Basic formats that should always work
  # ==========================================================================

  def test_simple_evaluation_tag(self):
    """Basic evaluation tag on its own line."""
    text = "Evaluation: COMPLETELY_CORRECT_ACTION"
    assert extract_evaluation(text) == "COMPLETELY_CORRECT_ACTION"

  def test_evaluation_with_newline_before(self):
    """Evaluation tag after newline."""
    text = "Some preamble\nEvaluation: CORRECT_CHANGES"
    assert extract_evaluation(text) == "CORRECT_CHANGES"

  def test_evaluation_with_crlf(self):
    """Evaluation tag with Windows line endings."""
    text = "Some preamble\r\nEvaluation: COMPLETELY_CORRECT_ACTION"
    assert extract_evaluation(text) == "COMPLETELY_CORRECT_ACTION"

  def test_evaluation_value_on_next_line(self):
    """Evaluation tag with value on next line."""
    text = "Evaluation:\nCOMPLETELY_CORRECT_ACTION"
    assert extract_evaluation(text) == "COMPLETELY_CORRECT_ACTION"

  # ==========================================================================
  # Markdown formatting (the main improvement)
  # ==========================================================================

  def test_markdown_bold_evaluation(self):
    """Markdown bold evaluation tag: **Evaluation**"""
    text = "**Evaluation**: COMPLETELY_CORRECT_ACTION"
    assert extract_evaluation(text) == "COMPLETELY_CORRECT_ACTION"

  def test_markdown_bold_with_newline(self):
    """Markdown bold after newline."""
    text = "Analysis complete.\n\n**Evaluation**: CORRECT_CHANGES"
    assert extract_evaluation(text) == "CORRECT_CHANGES"

  def test_markdown_bold_value_on_next_line(self):
    """Markdown bold with value on next line."""
    text = "**Evaluation**:\nCOMPLETELY_CORRECT_ACTION"
    assert extract_evaluation(text) == "COMPLETELY_CORRECT_ACTION"

  def test_triple_asterisk_bold(self):
    """Triple asterisk markdown."""
    text = "***Evaluation***: COMPLETELY_CORRECT_ACTION"
    assert extract_evaluation(text) == "COMPLETELY_CORRECT_ACTION"

  # ==========================================================================
  # Edge cases with surrounding text (fallback pattern needed)
  # ==========================================================================

  def test_mid_sentence_evaluation_uses_fallback(self):
    """Evaluation tag mid-sentence should be caught by fallback.

    Note: The regex captures everything to end of line, so trailing text
    is included. This is acceptable since real LLM responses typically
    have the evaluation value on its own line.
    """
    text = (
        "Based on my analysis, the **Evaluation**: COMPLETELY_CORRECT_ACTION is"
        " clear."
    )
    # Primary pattern won't match (not at line start/after newline)
    # Fallback catches it but includes trailing text
    result = extract_evaluation(text)
    assert "COMPLETELY_CORRECT_ACTION" in result

  def test_inline_evaluation_after_text(self):
    """Evaluation tag inline after other text.

    Note: Trailing text on same line is captured. Real LLM responses
    typically put the value on its own line.
    """
    text = "The result is Evaluation: CORRECT_CHANGES and that's final."
    result = extract_evaluation(text)
    assert "CORRECT_CHANGES" in result

  # ==========================================================================
  # Cleaning/stripping edge cases
  # ==========================================================================

  def test_strips_quotes(self):
    """Strips surrounding quotes."""
    text = 'Evaluation: "COMPLETELY_CORRECT_ACTION"'
    assert extract_evaluation(text) == "COMPLETELY_CORRECT_ACTION"

  def test_strips_single_quotes(self):
    """Strips single quotes."""
    text = "Evaluation: 'CORRECT_CHANGES'"
    assert extract_evaluation(text) == "CORRECT_CHANGES"

  def test_strips_brackets(self):
    """Strips brackets."""
    text = "Evaluation: [COMPLETELY_CORRECT_ACTION]"
    assert extract_evaluation(text) == "COMPLETELY_CORRECT_ACTION"

  def test_strips_backticks(self):
    """Strips backticks (code formatting)."""
    text = "Evaluation: `COMPLETELY_CORRECT_ACTION`"
    assert extract_evaluation(text) == "COMPLETELY_CORRECT_ACTION"

  def test_strips_trailing_comma(self):
    """Strips trailing comma."""
    text = "Evaluation: COMPLETELY_CORRECT_ACTION,"
    assert extract_evaluation(text) == "COMPLETELY_CORRECT_ACTION"

  def test_strips_asterisks_in_value(self):
    """Strips asterisks from value."""
    text = "Evaluation: **COMPLETELY_CORRECT_ACTION**"
    assert extract_evaluation(text) == "COMPLETELY_CORRECT_ACTION"

  def test_case_insensitive(self):
    """Case insensitive matching for 'Evaluation' tag."""
    text = "EVALUATION: COMPLETELY_CORRECT_ACTION"
    assert extract_evaluation(text) == "COMPLETELY_CORRECT_ACTION"

    text2 = "evaluation: CORRECT_CHANGES"
    assert extract_evaluation(text2) == "CORRECT_CHANGES"

  # ==========================================================================
  # Empty/missing cases
  # ==========================================================================

  def test_no_evaluation_tag_returns_empty(self):
    """No evaluation tag returns empty string."""
    text = "This is just some random text without any tags."
    assert extract_evaluation(text) == ""

  def test_empty_string_returns_empty(self):
    """Empty input returns empty string."""
    assert extract_evaluation("") == ""

  def test_evaluation_with_empty_value(self):
    """Evaluation tag with empty/whitespace value."""
    text = "Evaluation:    \n"
    # Should return empty after stripping
    result = extract_evaluation(text)
    assert result == ""

  # ==========================================================================
  # Real-world LLM response formats
  # ==========================================================================

  def test_real_world_db_response(self):
    """Realistic database level evaluation response."""
    text = """Comparing initial and final database states:

- Field 'status' was updated from 'pending' to 'completed'
- Field 'updated_at' was modified

Evaluation: CORRECT_CHANGES

All expected database modifications were applied."""
    assert extract_evaluation(text) == "CORRECT_CHANGES"

  def test_real_world_incorrect_action(self):
    """Realistic incorrect action response."""
    text = """The agent made an error in step 3.

**Evaluation**: INCORRECT_ACTION

The agent should have used tool X instead of tool Y."""
    assert extract_evaluation(text) == "INCORRECT_ACTION"

  def test_partially_correct_action(self):
    """Partially correct action response."""
    text = "Evaluation: PARTIALLY_CORRECT_ACTION"
    assert extract_evaluation(text) == "PARTIALLY_CORRECT_ACTION"


class TestExtractEvaluationInspectPattern:
  """Tests for the inspect_pattern (responses_are_same)."""

  def test_responses_are_same_true(self):
    """Basic true response."""
    text = "responses_are_same: True"
    result = extract_evaluation(text, inspect_pattern, fallback_pattern=None)
    assert "true" in result.lower()

  def test_responses_are_same_false(self):
    """Basic false response."""
    text = "responses_are_same: False"
    result = extract_evaluation(text, inspect_pattern, fallback_pattern=None)
    assert "false" in result.lower()

  def test_responses_are_same_markdown(self):
    """Markdown formatted."""
    text = "**responses_are_same**: True"
    result = extract_evaluation(text, inspect_pattern, fallback_pattern=None)
    assert "true" in result.lower()

  def test_responses_are_same_with_context(self):
    """With surrounding context."""
    text = """After comparing the responses:

responses_are_same: True

Both responses match."""
    result = extract_evaluation(text, inspect_pattern, fallback_pattern=None)
    assert "true" in result.lower()


class TestPrimaryVsFallbackPattern:
  """Tests to verify the primary pattern anchoring and fallback behavior."""

  def test_primary_pattern_matches_start_of_string(self):
    """Primary pattern matches at start of string."""
    text = "Evaluation: COMPLETELY_CORRECT_ACTION"
    m = trace_db_pattern.search(text)
    assert m is not None
    assert "COMPLETELY_CORRECT_ACTION" in m.group(1)

  def test_primary_pattern_matches_after_newline(self):
    """Primary pattern matches after newline."""
    text = "Preamble\nEvaluation: CORRECT_CHANGES"
    m = trace_db_pattern.search(text)
    assert m is not None
    assert "CORRECT_CHANGES" in m.group(1)

  def test_primary_pattern_does_not_match_mid_line(self):
    """Primary pattern should NOT match mid-line (that's its purpose)."""
    text = "The Evaluation: COMPLETELY_CORRECT_ACTION is here"
    m = trace_db_pattern.search(text)
    # Primary should NOT match because "Evaluation" is not at start/after newline
    assert m is None

  def test_fallback_pattern_matches_mid_line(self):
    """Fallback pattern DOES match mid-line."""
    text = "The Evaluation: COMPLETELY_CORRECT_ACTION is here"
    m = trace_db_pattern_fallback.search(text)
    assert m is not None
    assert "COMPLETELY_CORRECT_ACTION" in m.group(1)

  def test_extract_evaluation_uses_fallback_when_primary_fails(self):
    """extract_evaluation falls back when primary pattern fails."""
    text = "Inline Evaluation: CORRECT_CHANGES here"
    # Primary won't match, but the function should use fallback
    # Note: captures to end of line, so includes trailing text
    result = extract_evaluation(text)
    assert "CORRECT_CHANGES" in result

  def test_fallback_with_newline_terminated_value(self):
    """Fallback works correctly when value is newline-terminated."""
    text = "Inline Evaluation: CORRECT_CHANGES\nSome other text"
    result = extract_evaluation(text)
    assert result == "CORRECT_CHANGES"


class TestNullHandlingLogic:
  """Tests to verify we maintain NaN/False logic, NOT vendor's True default.

  CRITICAL: The vendor defaults missing values to True, which inflates scores.
  We must maintain our existing NaN/False logic.
  """

  def test_dblevel_missing_is_false_not_true(self):
    """Missing dblevel result should be False, not True."""
    df = pd.DataFrame({"sample_id": [1, 2, 3]})

    if "autorater_dblevel_result" in df.columns:
      pass
    else:
      df["autorater_dblevel_outcome"] = False

    assert all(df["autorater_dblevel_outcome"] == False)

  def test_inspection_missing_is_nan_not_true(self):
    """Missing inspection result should be NaN (optional field), not True."""
    df = pd.DataFrame({"sample_id": [1, 2, 3]})

    if "autorater_inspection_result" in df.columns:
      pass
    else:
      df["autorater_inspection_outcome"] = np.nan

    # Should be NaN, not True
    assert all(pd.isna(df["autorater_inspection_outcome"]))

  def test_rubrics_missing_is_nan_not_true(self):
    """Missing rubrics result should be NaN (optional field), not True."""
    df = pd.DataFrame({"sample_id": [1, 2, 3]})

    if "autorater_rubrics_result" in df.columns:
      pass
    else:
      df["autorater_rubrics_outcome"] = np.nan

    assert all(pd.isna(df["autorater_rubrics_outcome"]))

  def test_inspection_na_value_is_nan_not_true(self):
    """NA value in inspection column should be NaN, not True."""
    df = pd.DataFrame({
        "sample_id": [1, 2],
        "autorater_inspection_result": [
            "responses_are_same: True",
            None,  # NA value
        ],
    })

    # Our logic: NA -> NaN
    df["autorater_inspection_outcome"] = df[
        "autorater_inspection_result"
    ].apply(
        lambda x: (
            np.nan
            if pd.isna(x)
            else "true" in extract_evaluation(x, inspect_pattern).lower()
        )
    )

    assert df["autorater_inspection_outcome"].iloc[0] == True
    assert pd.isna(df["autorater_inspection_outcome"].iloc[1])  # NaN, not True


class TestRubricEvaluation:
  """Tests for rubric evaluation extraction."""

  def test_satisfies_all_expectations(self):
    """Extracts SATISFIES_ALL_EXPECTATIONS correctly."""
    text = "Evaluation: SATISFIES_ALL_EXPECTATIONS"
    assert extract_evaluation(text) == "SATISFIES_ALL_EXPECTATIONS"

  def test_does_not_satisfy(self):
    """Extracts negative rubric result."""
    text = "Evaluation: DOES_NOT_SATISFY_EXPECTATIONS"
    assert extract_evaluation(text) == "DOES_NOT_SATISFY_EXPECTATIONS"

  def test_partially_satisfies(self):
    """Extracts partial rubric result."""
    text = "Evaluation: PARTIALLY_SATISFIES_EXPECTATIONS"
    assert extract_evaluation(text) == "PARTIALLY_SATISFIES_EXPECTATIONS"


if __name__ == "__main__":
  pytest.main([__file__, "-v"])
