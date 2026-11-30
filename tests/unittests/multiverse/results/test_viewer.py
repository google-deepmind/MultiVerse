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

"""Tests for multiverse.results.viewer."""

import contextlib
import csv
import datetime
import io
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(
    0,
    os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "..", "..", "..")
    ),
)

from multiverse import config as multiverse_config
from multiverse.results import csv_report
from multiverse.results import viewer as v
from multiverse.verification import scoring


class TestVerifierDimensions(unittest.TestCase):

  def test_result_files_expose_scores_votes_and_majority_vote_verdict_representeres(
      self,
  ):
    sample_id = "00001_example"
    model = "model-x"
    votes = [{
        "voter_id": 1,
        "dblevel": {"verdict": True, "output_text": "Database state matches"},
        "final_response": {"verdict": True, "output_text": "Answer matches"},
        "instruction": {
            "verdict": True,
            "output_text": "Instructions followed",
        },
    }]
    content = {
        "query": "Example task",
        "model_name": model,
        "trajectory": [{
            "type": "ai",
            "data": {"content": "Traceback: retained execution diagnostic"},
        }],
        "termination_error": "Traceback: retained execution error",
        "verifier_votes": votes,
        "verifier_dblevel_majority_vote_verdict_representer": 1,
        "verifier_final_response_majority_vote_verdict_representer": 1,
        "verifier_instruction_majority_vote_verdict_representer": 1,
    }
    row = {
        "sample_id": sample_id,
        f"{model}_final_assertion_verdict": True,
        f"{model}_verifier_dblevel_verdict": True,
        f"{model}_verifier_final_response_verdict": True,
        f"{model}_verifier_instruction_verdict": True,
        f"{model}_verifier_dblevel_output_text": "Database state matches",
        f"{model}_verifier_dblevel_votes": "3/3",
    }
    with tempfile.TemporaryDirectory() as directory:
      result_path = os.path.join(directory, f"{sample_id}.json")
      raw_result = json.dumps(content)
      with open(result_path, "w") as output:
        output.write(raw_result)
      csv_path = os.path.join(directory, "result_summary.csv")
      with open(csv_path, "w", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=list(row))
        writer.writeheader()
        writer.writerow(row)
      with open(csv_path) as source:
        raw_csv = source.read()
      data = v.load_eval_data(directory)
      with open(result_path) as source:
        self.assertEqual(source.read(), raw_result)
      with open(csv_path) as source:
        self.assertEqual(source.read(), raw_csv)

    metrics = data["csv_summary"][sample_id][model]
    for key in (
        "final_assertion_verdict",
        "verifier_dblevel_verdict",
        "verifier_final_response_verdict",
        "verifier_instruction_verdict",
    ):
      self.assertIs(metrics[key], True)
    self.assertEqual(metrics["verifier_dblevel_votes"], "3/3")
    self.assertEqual(
        metrics["verifier_dblevel_output_text"], "Database state matches"
    )
    self.assertEqual(metrics["verifier_votes"], votes)
    for dim in ("dblevel", "final_response", "instruction"):
      self.assertEqual(
          metrics[f"verifier_{dim}_majority_vote_verdict_representer"], 1
      )
    model_data = data["samples"][0]["models"][model]
    self.assertNotIn("logs", model_data)
    self.assertNotIn("initial_db", model_data)
    self.assertNotIn("final_db", model_data)
    self.assertEqual(
        model_data["termination_error"], content["termination_error"]
    )

  def test_api_serves_summary_metrics_without_mutating_them(self):
    metrics = {
        "final_assertion_verdict": True,
        "verifier_dblevel_verdict": True,
        "verifier_votes": [{
            "voter_id": 1,
            "dblevel": {
                "verdict": True,
                "output_text": "Traceback in diagnostic is harmless",
            },
        }],
        "verifier_dimension_status": {"dblevel": "scored"},
        "verifier_dblevel_error": "Traceback: verifier diagnostic retained",
        "termination_error": "Traceback: execution diagnostic retained",
    }
    original = json.loads(json.dumps(metrics))
    sample = {
        "sample_id": "example",
        "query": "Task",
        "gold": None,
        "models": {
            "model": {"logs": [{"data": {"content": "Traceback: raw log"}}]}
        },
    }
    with mock.patch.object(
        v,
        "get_fresh_data",
        return_value={
            "samples": [sample],
            "sample_index": {"example": sample},
            "csv_summary": {"example": {"model": metrics}},
            "eval_name": "run",
        },
    ):
      client = v.app.test_client()
      response = client.get("/api/data")
      detail = client.get("/api/sample/example")
    self.assertEqual(response.status_code, 200)
    served = response.get_json()["csv_summary"]["example"]["model"]
    self.assertEqual(served, original)
    self.assertEqual(metrics, original)
    self.assertEqual(
        detail.get_json()["models"]["model"]["logs"],
        sample["models"]["model"]["logs"],
    )


class TestLazyResultLoading(unittest.TestCase):

  def setUp(self):
    temporary = tempfile.TemporaryDirectory()
    self.addCleanup(temporary.cleanup)
    self.directory = temporary.name
    self.eval_dir = os.path.join(self.directory, "eval")
    os.makedirs(self.eval_dir)
    environment = mock.patch.dict(
        os.environ,
        {
            "MULTIVERSE_VIEWER_CACHE_DIR": os.path.join(
                self.directory, "cache"
            ),
        },
    )
    environment.start()
    self.addCleanup(environment.stop)

  def write_result(self, sample_id, **changes):
    content = {
        "query": "Read the message",
        "model_name": "model",
        "available_services": ["mail"],
        "trajectory": [
            {"type": "human", "data": {"content": "Read the message"}},
            {
                "type": "ai",
                "data": {
                    "content": ["Hello", {"text": " world"}],
                    "tool_calls": [{"name": "mail_read", "args": {"id": 1}}],
                },
            },
            {
                "type": "ai",
                "data": {"content": ""},
            },
            {
                "tool_call_results": [
                    {
                        "name": "mail_read",
                        "response": {"body": "A large result"},
                    },
                    {
                        "name": "mail_read",
                        "response": {"body": "Another result"},
                    },
                ],
                "time_taken": "00:00:12",
                "final_assertion_passed": True,
            },
        ],
        "initial_db_state": {"large": ["source state"] * 1000},
        "final_db_state": {"large": ["changed state"] * 1000},
        "gold_final_db_state": {"large": ["gold state"] * 1000},
        "number_of_model_calls": 4,
        "number_of_tool_calls": 2,
        "termination_reason": "completed",
        "verifier_votes": [{"voter_id": 1, "dblevel": {"verdict": True}}],
        **changes,
    }
    path = os.path.join(self.eval_dir, sample_id + ".json")
    with open(path, "w") as output:
      json.dump(content, output)
    return path, content

  def full_data(self, data):
    return {
        **data,
        "eval_name": "eval",
        "sample_index": {s["sample_id"]: s for s in data["samples"]},
    }

  def test_assertion_verdict_when_trajectory_ends_with_a_message(self):
    last_message = {
        "type": "ai",
        "data": {"content": "Done"},
        "final_assertion_passed": False,
        "time_taken": "00:45 minutes",
        "tool_call_results": [{"name": "stray"}],
    }
    for verdict in (True, False, None):
      with self.subTest(verdict=verdict):
        self.write_result(
            "00001_first",
            trajectory=[last_message],
            final_assertion_verdict=verdict,
        )
        data = v.load_eval_data(self.eval_dir)
        model = data["samples"][0]["models"]["model"]
        self.assertIs(model["success"], verdict)
        self.assertIsNone(model["time_taken"])
        self.assertEqual(model["_tool_call_results"], [])
        self.assertEqual(
            v._summary_tool_call_results({"logs": [last_message]}), []
        )

  def test_summary_does_not_materialize_large_json_fields(self):
    path, original = self.write_result("00001_first")
    with mock.patch.object(
        v.json, "load", side_effect=AssertionError("Full JSON load")
    ):
      data = v.load_eval_data(self.eval_dir)
    model = data["samples"][0]["models"]["model"]
    self.assertNotIn("logs", model)
    self.assertNotIn("initial_db", model)
    self.assertNotIn("final_db", model)
    self.assertEqual(model["tool_apis"], ["mail"])
    self.assertEqual(model["number_of_turns"], 1)
    self.assertEqual(model["number_of_model_calls"], 4)
    self.assertEqual(model["number_of_tool_calls"], 2)
    self.assertEqual(model["time_taken"], "00:00:12")
    self.assertEqual(
        model["_verbosity"], {"total_chars": 11, "num_responses": 2}
    )
    self.assertEqual(model["_tool_call_results"], [{"name": "mail_read"}] * 2)
    self.assertEqual(
        data["csv_summary"]["00001_first"]["model"]["verifier_votes"],
        original["verifier_votes"],
    )
    with open(path) as source:
      self.assertEqual(json.load(source), original)

  def test_service_filters_use_called_connectors_from_either_shape(self):
    for index, names in enumerate((["mail", "drive"], [])):
      self.write_result(
          f"0000{index}_example",
          available_services=names,
          environment_config={
              "available_services": [
                  {"connector": "MAIL"},
                  {"connector": "CLOCK"},
              ]
          },
      )
    models = [
        sample["models"]["model"]
        for sample in v.load_eval_data(self.eval_dir)["samples"]
    ]
    self.assertEqual(len(models), 2)
    self.assertEqual(
        [m["available_services"] for m in models],
        [["mail", "drive"], ["mail", "clock"]],
    )
    for model in models:
      self.assertEqual(model["tool_apis"], ["mail"])

  def test_turns_are_the_recorded_number_not_a_count_of_user_entries(self):
    # A multi-turn trajectory ends with the empty user entry of the finished
    # dialogue: three `human` entries for two agent turns.
    dialogue = [
        {"type": "human", "data": {"content": "USER_QUERY:\nfirst"}},
        {"type": "ai", "data": {"content": "question"}},
        {"type": "human", "data": {"content": "answer"}},
        {"type": "ai", "data": {"content": "done"}},
        {"type": "human", "data": {"content": ""}},
    ]
    self.write_result("00001_recorded", trajectory=dialogue, number_of_turns=2)
    self.write_result("00002_unrecorded", trajectory=dialogue)

    data = v.load_eval_data(self.eval_dir)

    turns = {
        sample["sample_id"]: sample["models"]["model"]["number_of_turns"]
        for sample in data["samples"]
    }
    self.assertEqual(turns, {"00001_recorded": 2, "00002_unrecorded": 3})

  def test_details_read_only_selected_files_and_preserve_display_overlay(self):
    selected_path, selected = self.write_result("00001_selected")
    self.write_result("00002_unselected")
    data = self.full_data(v.load_eval_data(self.eval_dir))
    cached = data["sample_index"]["00001_selected"]["models"]["model"]
    cached["skipped"] = (
        True  # A published-display adapter can override metadata.
    )
    with (
        mock.patch.object(v, "get_fresh_data", return_value=data),
        mock.patch.object(
            v, "_load_gold_for_sample", return_value={"logs": ["gold"]}
        ),
        mock.patch.object(v.json, "load", wraps=json.load) as read,
    ):
      response = v.app.test_client().get("/api/sample/00001_selected")
    self.assertEqual(response.status_code, 200)
    self.assertEqual(
        [call.args[0].name for call in read.call_args_list], [selected_path]
    )
    detail = response.get_json()
    model = detail["models"]["model"]
    self.assertEqual(model["logs"], selected["trajectory"])
    self.assertEqual(model["initial_db"], selected["initial_db_state"])
    self.assertEqual(model["final_db"], selected["final_db_state"])
    self.assertTrue(model["skipped"])
    self.assertEqual(detail["gold"], {"logs": ["gold"]})
    self.assertFalse(any(key.startswith("_") for key in model))
    self.assertNotIn("logs", cached)
    self.assertNotIn("gold", data["sample_index"]["00001_selected"])

  def test_persistent_summary_reuse_and_source_invalidation(self):
    self.write_result("00001_first")
    first = v.load_eval_data(self.eval_dir)
    with mock.patch.object(
        v,
        "_read_result_summary",
        side_effect=AssertionError("Rescanned result"),
    ):
      self.assertEqual(v.load_eval_data(self.eval_dir), first)
    self.write_result("00001_first", number_of_model_calls=12345)
    with mock.patch.object(
        v, "_read_result_summary", wraps=v._read_result_summary
    ) as scan:
      updated = v.load_eval_data(self.eval_dir)
    self.assertEqual(scan.call_count, 1)
    self.assertEqual(
        updated["samples"][0]["models"]["model"]["number_of_model_calls"], 12345
    )

  def test_compact_analytics_match_original_trajectory_semantics(self):
    self.write_result("00001_first")
    data = self.full_data(v.load_eval_data(self.eval_dir))
    data["csv_summary"]["00001_first"]["model"].update({
        "final_assertion_verdict": True,
        "verifier_dblevel_verdict": True,
    })
    with mock.patch.object(v, "get_fresh_data", return_value=data):
      client = v.app.test_client()
      calls = client.get("/api/analytics/tool_calls").get_json()
      success = client.get("/api/analytics/tool_success").get_json()
      verbosity = client.get("/api/analytics/verbosity").get_json()
    self.assertEqual(
        calls,
        {
            "by_api": {"mail": {"mail_read": {"model": 2}}},
            "by_model": {"model": 2},
        },
    )
    self.assertEqual(
        success["per_tool"],
        {
            "mail": {"mail_read": {"model": {"pass": 1, "total": 1}}},
        },
    )
    self.assertEqual(
        verbosity["samples"][0]["models"]["model"],
        {
            "total_chars": 11,
            "num_responses": 2,
        },
    )

  def test_verifier_failure_reaches_the_loader_and_combined_viewer_routes(self):
    sample_id = "00001_example"
    model = "org/model"
    path, original = self.write_result(
        sample_id,
        model_name=model,
        reference_response="Answer",
        final_assertion_verdict=True,
    )
    original["sample_id"] = sample_id
    with open(path, "w") as out:
      json.dump(original, out)
    other_dir = os.path.join(self.directory, "other")
    os.mkdir(other_dir)
    legacy = {**original, "verifier_dblevel_verdict": True}
    with open(os.path.join(other_dir, sample_id + ".json"), "w") as out:
      json.dump(legacy, out)

    # Only replace the rater call. The scorer decides which fields survive
    # an incomplete vote and writes its real result back to disk.
    with mock.patch.object(
        scoring, "_run_verifiers_inplace", return_value=False
    ):
      self.assertFalse(
          scoring.run_verifiers(path, verifier_model="test", votes=1)
      )
    with open(path) as source:
      raw_failure = source.read()
    result = json.loads(raw_failure)
    expected = {
        "verifier_dblevel_status": "error",
        "verifier_final_response_status": "error",
        "verifier_instruction_status": "not_applicable",
    }
    self.assertNotIn("verifier_dblevel_error", result)
    self.assertEqual(result["verifier_dimension_status"]["dblevel"], "error")

    frame = csv_report.build_unpublished_summary(self.eval_dir)
    for data in (
        v.load_eval_data(self.eval_dir),
        v.load_eval_data(self.eval_dir, summary_frame=frame),
        v.load_eval_data(
            self.eval_dir,
            summary_frame=frame.drop(
                columns=[f"{model}_{field}" for field in expected]
            ),
        ),
    ):
      metrics = data["csv_summary"][sample_id][model]
      self.assertEqual({field: metrics[field] for field in expected}, expected)
      self.assertIs(metrics["final_assertion_verdict"], True)

    with (
        mock.patch.object(v, "EVAL_DIRS", [self.eval_dir, other_dir]),
        mock.patch.dict(v._data_cache, {"key": None, "data": None}),
    ):
      client = v.app.test_client()
      page = client.get("/api/data").get_json()
      detail = client.get(f"/api/sample/{sample_id}").get_json()
      runs = {m["eval_name"]: k for k, m in page["models_meta"].items()}
      for columns in (page["csv_summary"][sample_id], detail["models"]):
        failed = columns[runs["eval"]]
        self.assertEqual({field: failed[field] for field in expected}, expected)
        self.assertFalse(
            any(field in columns[runs["other"]] for field in expected)
        )
      counts = client.get("/api/analytics/tool_success").get_json()
      self.assertEqual(
          counts["per_tool"]["mail"]["mail_read"],
          {runs["other"]: {"pass": 1, "total": 1}},
      )
    with open(path) as source:
      self.assertEqual(source.read(), raw_failure)

  def test_legacy_scores_fill_from_votes_and_rater_text(self):
    votes_id = "00001_votes"
    text_id = "00002_text"
    for sid, extra in (
        (votes_id, {"verifier_votes": [{"instruction": {"verdict": False}}]}),
        (
            text_id,
            {
                "verifier_instruction_output_text": (
                    "Evaluation: FAILS_TO_SATISFY_AT_LEAST_ONE_EXPECTATION"
                )
            },
        ),
    ):
      self.write_result(
          sid,
          final_assertion_verdict=True,
          verifier_dblevel_verdict=True,
          **extra,
      )
    csv_path = os.path.join(self.eval_dir, "result_summary.csv")
    direct = v.load_eval_data(self.eval_dir)
    with open(csv_path, "w") as out:
      out.write("sample_id,model_final_assertion_verdict\n")
      for sid in (votes_id, text_id):
        out.write(f"{sid},True\n")
    for data in (direct, v.load_eval_data(self.eval_dir)):
      for sid in (votes_id, text_id):
        self.assertIs(
            data["csv_summary"][sid]["model"]["verifier_instruction_verdict"],
            False,
        )
      with mock.patch.object(v, "get_fresh_data", return_value=data):
        rates = (
            v.app.test_client().get("/api/analytics/tool_success").get_json()
        )
      self.assertEqual(
          rates["per_tool"]["mail"]["mail_read"]["model"],
          {"pass": 0, "total": 2},
      )

  def test_csv_dimension_statuses_and_legacy_errors_in_tool_success(self):
    response_error = {
        "verifier_dblevel_status": "scored",
        "verifier_final_response_status": "error",
        "verifier_instruction_status": "not_applicable",
    }
    rows = []
    for sid, assertion, db, plan, setup_error in (
        ("00001_unresolved_response", True, True, response_error, None),
        ("00002_legacy_pass", True, True, {}, None),
        ("00003_pending_db", False, None, {}, None),
        ("00004_setup_error", True, True, {}, "Could not initialize Drive"),
    ):
      self.write_result(sid, verifier_votes=[], setup_errors=setup_error)
      metrics = {
          "final_assertion_verdict": assertion,
          "verifier_dblevel_verdict": db,
          "verifier_final_response_error": "past rater diagnostic",
          **plan,
      }
      rows.append(
          {"sample_id": sid, **{f"model_{k}": v for k, v in metrics.items()}}
      )
    with open(os.path.join(self.eval_dir, "result_summary.csv"), "w") as out:
      writer = csv.DictWriter(out, fieldnames=rows[0])
      writer.writeheader()
      writer.writerows(rows)
    data = self.full_data(v.load_eval_data(self.eval_dir))
    self.assertEqual(
        data["csv_summary"]["00004_setup_error"]["model"]["setup_errors"],
        "Could not initialize Drive",
    )
    with mock.patch.object(v, "get_fresh_data", return_value=data):
      summary = (
          v.app.test_client().get("/api/analytics/tool_success").get_json()
      )
    self.assertEqual(
        summary["per_api"], {"mail": {"model": {"pass": 2, "total": 2}}}
    )

  def test_previous_summary_schema_is_ignored_with_matching_signature(self):
    cache_path, signature = v._summary_cache_info(self.eval_dir)
    with mock.patch.object(
        v, "_SUMMARY_CACHE_VERSION", v._SUMMARY_CACHE_VERSION - 1
    ):
      v._write_cached_summary(cache_path, signature, {"obsolete": True})
    self.assertIsNone(v._read_cached_summary(cache_path, signature))

  def test_csv_and_run_metadata_changes_invalidate_live_and_disk_cache(self):
    self.write_result("00001_first")
    v.load_eval_data(self.eval_dir)
    with mock.patch.object(v, "EVAL_DIRS", [self.eval_dir]):
      before = v._combined_signature()
      csv_path = os.path.join(self.eval_dir, "result_summary.csv")
      with open(csv_path, "w") as output:
        output.write(
            "sample_id,model_final_assertion_verdict\n00001_first,False\n"
        )
      after_csv = v._combined_signature()
      self.assertNotEqual(before, after_csv)
      updated = v.load_eval_data(self.eval_dir)
      self.assertIs(
          updated["csv_summary"]["00001_first"]["model"][
              "final_assertion_verdict"
          ],
          False,
      )
      with open(
          os.path.join(self.eval_dir, "run_metadata.json"), "w"
      ) as output:
        json.dump({"dataset_sample_dir": "/new/reference/path"}, output)
      self.assertNotEqual(after_csv, v._combined_signature())

  def test_live_viewer_refreshes_when_a_linked_csv_target_changes(self):
    sample_id = "00001_first"
    self.write_result(sample_id)
    target = os.path.join(self.directory, "scores.csv")
    os.symlink(target, os.path.join(self.eval_dir, "result_summary.csv"))
    with (
        mock.patch.object(v, "EVAL_DIRS", [self.eval_dir]),
        mock.patch.dict(v._data_cache, {"key": None, "data": None}),
    ):
      client = v.app.test_client()
      for verdict in (True, False):
        with open(target, "w") as out:
          out.write(
              f"sample_id,model_final_assertion_verdict\n{sample_id},{verdict}\n"
          )
        response = client.get("/api/data")
        self.assertEqual(response.status_code, 200)
        metrics = response.get_json()["csv_summary"][sample_id]["model"]
        self.assertIs(metrics["final_assertion_verdict"], verdict)

  def test_generated_csv_does_not_trigger_an_immediate_second_reload(self):
    def load():
      with open(
          os.path.join(self.eval_dir, "result_summary.csv"), "w"
      ) as output:
        output.write(
            "sample_id,model_final_assertion_verdict\n00001_first,True\n"
        )
      return {
          "samples": [],
          "csv_summary": {},
          "source_signatures": v._combined_signature(),
      }

    with (
        mock.patch.object(v, "EVAL_DIRS", [self.eval_dir]),
        mock.patch.object(
            v, "_data_cache", {"key": None, "signature": None, "data": None}
        ),
        mock.patch.object(v, "_load_combined", side_effect=load) as loader,
    ):
      first = v.get_fresh_data()
      self.assertIs(v.get_fresh_data(), first)
    self.assertEqual(loader.call_count, 1)


class TestTerminationDisplay(unittest.TestCase):

  def test_policy_refusal_preserves_recorded_category(self):
    result = {"termination_reason": "policy_block"}
    self.assertEqual(
        v._termination_display_fields(result),
        {
            "termination_category": "policy_block",
            "termination_source": "result_json:termination_reason",
        },
    )

  def test_reason_outside_the_taxonomy_is_unknown(self):
    result = {"termination_reason": "wall_clock_limit"}
    self.assertEqual(
        v._termination_display_fields(result),
        {
            "termination_category": "unknown",
            "termination_source": "result_json:termination_reason",
        },
    )
    self.assertEqual(result["termination_reason"], "wall_clock_limit")

  def test_abort_marker_prose_does_not_invent_a_terminal_category(self):
    result = {
        "trajectory": [{
            "type": "system",
            "data": {"content": "[run aborted] context length exceeded"},
        }]
    }
    self.assertEqual(
        v._termination_display_fields(result),
        {"termination_category": None, "termination_source": None},
    )

  def test_model_refusal_prose_does_not_invent_a_terminal_category(self):
    self.assertIsNone(
        v._termination_display_fields({
            "trajectory": [{"type": "ai", "data": {"content": "I cannot help"}}]
        })["termination_category"]
    )

  def test_skip_without_disposition_or_reason_is_an_untyped_skip(self):
    display = v._termination_display_fields(
        {"skipped": True, "skip_reason": "unreadable result file: bad JSON"},
        source="csv",
    )
    self.assertEqual(
        display,
        {
            "termination_category": "untyped_skip",
            "termination_source": "csv:untyped_skip",
        },
    )

  def test_unreadable_result_file_is_served_as_an_untyped_skip(self):
    from multiverse.results.csv_report import generate_csv

    with tempfile.TemporaryDirectory() as directory:
      eval_dir = os.path.join(directory, "eval")
      os.makedirs(eval_dir)
      # The file that cannot be read is the first of the run. It is a result
      # of the model that the readable file names.
      with open(os.path.join(eval_dir, "00001_unreadable.json"), "w") as output:
        output.write('{"sample_id": "00001_unreadable", ')
      with open(os.path.join(eval_dir, "00002_readable.json"), "w") as output:
        json.dump(
            {
                "sample_id": "00002_readable",
                "model_name": "model",
                "query": "Task",
                "final_assertion_verdict": True,
                "termination_reason": "completed",
            },
            output,
        )
      environment = {
          "MULTIVERSE_VIEWER_CACHE_DIR": os.path.join(directory, "cache")
      }
      with mock.patch.dict(os.environ, environment):
        generate_csv("eval", force=True, eval_dir=eval_dir)
        data = v.load_eval_data(eval_dir)

    metrics = data["csv_summary"]["00001_unreadable"]["model"]
    self.assertIs(metrics["skipped"], True)
    self.assertEqual(metrics["termination_category"], "untyped_skip")
    self.assertEqual(metrics["termination_source"], "csv:untyped_skip")
    self.assertEqual(
        data["csv_summary"]["00002_readable"]["model"]["termination_category"],
        "completed",
    )
    models = {s["sample_id"]: s["models"] for s in data["samples"]}
    self.assertEqual(
        {sample: list(columns) for sample, columns in models.items()},
        {"00001_unreadable": ["model"], "00002_readable": ["model"]},
    )
    unreadable = models["00001_unreadable"]["model"]
    self.assertIs(unreadable["skipped"], True)
    self.assertNotIn("termination_category", unreadable)

  def test_typed_failure_classifies_skeleton_without_termination_reason(self):
    display = v._termination_display_fields({
        "skipped": True,
        "skip_kind": "transient_infra",
        "failure_disposition": {
            "disposition": "transient_infra",
            "error_kind": "rate_limit",
            "provider": "openai",
            "http_status": 429,
        },
    })
    self.assertEqual(display["termination_category"], "transient_infra")
    self.assertEqual(
        display["termination_source"], "result_json:failure_disposition"
    )

  def test_invalid_or_conflicting_disposition_remains_unresolved(self):
    for record in (
        {"disposition": "transient_infra", "error_kind": "rate_limit"},
        {"disposition": "invented", "error_kind": "rate_limit"},
    ):
      with self.subTest(record=record):
        display = v._termination_display_fields({
            "skip_kind": "setup_infra",
            "failure_disposition": record,
            "skip_reason": "context window exceeded",
        })
        self.assertEqual(display["termination_category"], "unresolved")

  def test_lightweight_api_retains_runtime_and_failure_evidence_without_logs(
      self,
  ):
    disposition = {"disposition": "transient_infra", "error_kind": "rate_limit"}
    model = {
        "time_taken": "00:01:23",
        "number_of_turns": 2,
        "number_of_model_calls": 4,
        "number_of_tool_calls": 7,
        "skipped": True,
        "skip_kind": "transient_infra",
        "failure_disposition": disposition,
        "termination_category": "transient_infra",
        "termination_source": "result_json:failure_disposition",
        "logs": ["large trajectory"],
        "initial_db": {"large": "database"},
    }
    with mock.patch.object(
        v,
        "get_fresh_data",
        return_value={
            "samples": [{
                "sample_id": "example",
                "query": "Task",
                "models": {"model": model},
            }],
            "csv_summary": {},
            "eval_name": "run",
        },
    ):
      response = v.app.test_client().get("/api/data")
    self.assertEqual(response.status_code, 200)
    payload = response.get_json()["samples"][0]["models"]["model"]
    for field in (
        "time_taken",
        "number_of_turns",
        "number_of_model_calls",
        "number_of_tool_calls",
        "failure_disposition",
        "termination_category",
        "termination_source",
    ):
      self.assertEqual(payload[field], model[field])
    self.assertNotIn("logs", payload)
    self.assertNotIn("initial_db", payload)


class TestViewerPages(unittest.TestCase):

  def test_rebuilt_index_is_visible_without_restarting_the_server(self):
    with tempfile.TemporaryDirectory() as directory:
      path = os.path.join(directory, "index.html")
      with mock.patch.object(v.app, "_static_folder", directory):
        client = v.app.test_client()
        for bundle in ("first.js", "rebuilt.js"):
          html = f'<script src="/static/assets/{bundle}"></script>'
          with open(path, "w") as output:
            output.write(html)
          response = client.get("/")
          self.assertEqual(response.status_code, 200)
          self.assertEqual(response.get_data(as_text=True), html)

  def test_index_serves_its_committed_assets(self):
    client = v.app.test_client()
    response = client.get("/")
    self.assertEqual(response.status_code, 200)
    paths = re.findall(
        r'(?:src|href)="(/static/assets/[^\"]+)"',
        response.get_data(as_text=True),
    )
    self.assertGreaterEqual(len(paths), 2)
    for path in paths:
      with self.subTest(path=path):
        asset = client.get(path)
        self.assertEqual(asset.status_code, 200)
        self.assertTrue(asset.get_data())

  def test_assertion_detail_renders_the_saved_code(self):
    with mock.patch.object(
        v,
        "get_fresh_data",
        return_value={
            "csv_summary": {
                "00001_example": {"model-x": {"assertion_code": "assert 2 < 3"}}
            }
        },
    ):
      response = v.app.test_client().get(
          "/assertion-code/00001_example?model=model-x"
      )
    self.assertEqual(response.status_code, 200)
    self.assertIn("assert 2 &lt; 3", response.get_data(as_text=True))


class TestGoldToChatLogs(unittest.TestCase):

  def test_explicit_message_group_keeps_text_and_calls_together(self):
    gold = {
        "steps": [
            {
                "text": {
                    "content": "I will read both records.",
                    "role": "AGENT",
                },
                "assistant_message_id": 4,
            },
            {
                "function_call": {"name": "read_a", "arguments": {"id": "a"}},
                "assistant_message_id": 4,
            },
            {
                "function_call": {"name": "read_b", "arguments": {"id": "b"}},
                "assistant_message_id": 4,
            },
            {
                "function_call_response": {
                    "name": "read_a",
                    "arguments": {"result": "A"},
                }
            },
            {
                "function_call_response": {
                    "name": "read_b",
                    "arguments": {"result": "B"},
                }
            },
            {"text": {"content": "Done", "role": "AGENT"}},
        ]
    }
    logs = v._gold_to_chat_logs(gold)
    self.assertEqual(len(logs), 3)
    self.assertEqual(logs[0]["data"]["content"], "I will read both records.")
    self.assertEqual(
        logs[0]["data"]["tool_calls"],
        [
            {"id": "gold-0", "name": "read_a", "args": {"id": "a"}},
            {"id": "gold-1", "name": "read_b", "args": {"id": "b"}},
        ],
    )
    self.assertEqual(logs[1]["data"]["content"], "Done")
    self.assertEqual(
        logs[2]["tool_call_results"],
        [
            {"id": "gold-0", "response": "A"},
            {"id": "gold-1", "response": "B"},
        ],
    )

  def test_unmarked_text_and_calls_stay_separate(self):
    gold = {
        "steps": [
            {"text": {"content": "Plan", "role": "AGENT"}},
            {"function_call": {"name": "read_a", "arguments": {}}},
            {"function_call": {"name": "read_b", "arguments": {}}},
        ]
    }
    self.assertEqual(len(v._gold_to_chat_logs(gold)), 3)

  def test_malformed_group_is_not_silently_rendered_as_valid(self):
    gold = {
        "steps": [
            {
                "text": {"content": "User request", "role": "USER"},
                "assistant_message_id": 1,
            },
            {
                "function_call": {"name": "read_a", "arguments": {}},
                "assistant_message_id": 1,
            },
        ]
    }
    with self.assertRaisesRegex(ValueError, "AGENT text"):
      v._gold_to_chat_logs(gold)

  def test_roles_map_to_chat_entry_types(self):
    gold = {
        "steps": [
            {"text": {"content": "system prompt", "role": "UNSPECIFIED_ROLE"}},
            {"text": {"content": "do the thing", "role": "USER"}},
            {"text": {"content": "on it", "role": "AGENT"}},
        ]
    }
    logs = v._gold_to_chat_logs(gold)
    self.assertEqual([e["type"] for e in logs], ["system", "human", "ai"])
    self.assertEqual(logs[1]["data"]["content"], "do the thing")

  def test_function_call_paired_with_response_into_carrier(self):
    gold = {
        "steps": [
            {
                "function_call": {
                    "name": "gridwell_mail_send",
                    "arguments": {"to": "a"},
                }
            },
            {
                "function_call_response": {
                    "name": "gridwell_mail_send",
                    "arguments": {"result": "ok"},
                }
            },
        ]
    }
    logs = v._gold_to_chat_logs(gold)
    # The call becomes an ai entry with one tool_call carrying an id...
    call_entry = logs[0]
    self.assertEqual(call_entry["type"], "ai")
    tc = call_entry["data"]["tool_calls"][0]
    self.assertEqual(tc["name"], "gridwell_mail_send")
    self.assertEqual(tc["args"], {"to": "a"})
    # ...and the response lands in the trailing carrier keyed by that id, which
    # is exactly where ChatView reads tool responses from (last entry only).
    carrier = logs[-1]
    self.assertEqual(
        carrier["tool_call_results"], [{"id": tc["id"], "response": "ok"}]
    )
    # Carrier renders nothing: empty content, no tool_calls.
    self.assertEqual(carrier["data"]["content"], "")
    self.assertEqual(carrier["data"]["tool_calls"], [])

  def test_only_leading_unset_role_text_is_system_prompt(self):
    # RoleType only has USER/AGENT/UNSPECIFIED_ROLE; unset-role text leads as the
    # system prompt but recurs mid-trajectory as an injected instruction. Only
    # the leading one should be a (collapsible) system entry — the later one is
    # a human-side message, not a second "System Prompt".
    gold = {
        "steps": [
            {"text": {"content": "SYSTEM", "role": "UNSPECIFIED_ROLE"}},
            {"text": {"content": "do it", "role": "USER"}},
            {"function_call": {"name": "f", "arguments": {}}},
            {
                "text": {
                    "content": "double-check values",
                    "role": "UNSPECIFIED_ROLE",
                }
            },
        ]
    }
    logs = v._gold_to_chat_logs(gold)
    types = [e["type"] for e in logs]
    self.assertEqual(types.count("system"), 1)
    self.assertEqual(logs[0]["type"], "system")
    # The mid-trajectory unset-role instruction is a hint of the annotator.
    self.assertEqual(
        logs[-1], {"type": "hint", "data": {"content": "double-check values"}}
    )

  def _text_types(self, steps, multiturn):
    logs = v._gold_to_chat_logs({"steps": steps}, multiturn=multiturn)
    return [
        (e["type"], e["data"]["content"]) for e in logs if e["data"]["content"]
    ]

  def test_code_step_is_shown_as_the_tool_call_it_records(self):
    gold = {
        "steps": [{
            "code": {
                "code": (
                    "# Function Call: githut.search_repositories\n"
                    'githut.search_repositories(\n    query="sdk",\n'
                    "    page=1,\n    owner=None\n)"
                ),
                "code_output": '{\n  "result": "{\'items\': []}"\n}',
            }
        }]
    }
    logs = v._gold_to_chat_logs(gold)

    self.assertEqual(
        logs[0]["data"]["tool_calls"],
        [{
            "id": "gold-0",
            "name": "githut_search_repositories",
            "args": {"query": "sdk", "page": 1, "owner": None},
        }],
    )
    self.assertEqual(
        logs[-1]["tool_call_results"],
        [{"id": "gold-0", "response": "{'items': []}"}],
    )

  def test_code_step_that_is_not_one_call_stays_code(self):
    gold = {"steps": [{"code": {"code": "# f(x=1)", "code_output": ""}}]}
    logs = v._gold_to_chat_logs(gold)

    self.assertEqual(logs[0]["data"]["tool_calls"], [])
    self.assertIn("```python", logs[0]["data"]["content"])

  def test_user_step_after_a_tool_response_is_a_hint(self):
    steps = [
        {"text": {"content": "USER_QUERY:\nreply", "role": "USER"}},
        {"function_call": {"name": "f", "arguments": {}}},
        {"function_call_response": {"name": "f", "arguments": {"result": 1}}},
        {"text": {"content": "tag the requester", "role": "USER"}},
    ]
    for multiturn in (False, True):
      with self.subTest(multiturn=multiturn):
        self.assertEqual(
            self._text_types(steps, multiturn),
            [("human", "USER_QUERY:\nreply"), ("hint", "tag the requester")],
        )

  def test_user_step_after_the_query_is_a_hint(self):
    steps = [
        {"text": {"content": "USER_QUERY:\nreply", "role": "USER"}},
        {"text": {"content": "re-read the instructions", "role": "USER"}},
        {"function_call": {"name": "f", "arguments": {}}},
    ]
    self.assertEqual(
        self._text_types(steps, multiturn=True)[1],
        ("hint", "re-read the instructions"),
    )

  def test_user_step_after_an_agent_message_is_a_reply_only_in_multi_turn(self):
    steps = [
        {"text": {"content": "USER_QUERY:\nbook it", "role": "USER"}},
        {"text": {"content": "Which time?", "role": "AGENT"}},
        {"text": {"content": "6:30pm", "role": "USER"}},
    ]
    self.assertEqual(
        self._text_types(steps, multiturn=True)[-1], ("human", "6:30pm")
    )
    self.assertEqual(
        self._text_types(steps, multiturn=False)[-1], ("hint", "6:30pm")
    )

  def test_no_responses_means_no_carrier(self):
    gold = {"steps": [{"text": {"content": "hi", "role": "USER"}}]}
    logs = v._gold_to_chat_logs(gold)
    self.assertTrue(all("tool_call_results" not in e for e in logs))

  def test_empty_steps(self):
    self.assertEqual(v._gold_to_chat_logs({"steps": []}), [])
    self.assertEqual(v._gold_to_chat_logs({}), [])


class TestInputReferenceFromMetadata(unittest.TestCase):

  def test_prefers_runner_command_absolute_input(self):
    meta = {
        "command": "multiverse eval --input data/ST",
        "runner_command": "python runner.py --input /abs/data/ST",
    }
    self.assertEqual(v._input_reference_from_metadata(meta), "/abs/data/ST")

  def test_falls_back_to_command_and_resolves_relative(self):
    meta = {"command": "multiverse eval --input data/x.parquet"}
    got = v._input_reference_from_metadata(meta)
    self.assertTrue(got.endswith("data/x.parquet"))
    self.assertTrue(os.path.isabs(got))

  def test_equals_form(self):
    meta = {"runner_command": "python runner.py --input=/abs/y.parquet"}
    self.assertEqual(v._input_reference_from_metadata(meta), "/abs/y.parquet")

  def test_hub_reference_is_kept_as_it_is(self):
    reference = "hf://datasets/google/MultiVerse@v1.1.0/data/ST"
    meta = {"command": f"multiverse eval --input {reference}"}
    self.assertEqual(v._input_reference_from_metadata(meta), reference)

  def test_none_when_no_input(self):
    meta = {"command": "multiverse eval --eval_name foo"}
    self.assertIsNone(v._input_reference_from_metadata(meta))


class TestDbDiffView(unittest.TestCase):
  """The 3-way diff page reads the newest timestamped result file."""

  def _serve(self, files):
    import json
    import tempfile
    from unittest import mock

    eval_dir = tempfile.mkdtemp()
    for name, marker in files.items():
      with open(os.path.join(eval_dir, name), "w") as f:
        json.dump({"db_diff": marker}, f)
    data = v.load_eval_data(eval_dir)
    model = data["samples"][0]["models"].keys()
    key = next(iter(model))
    data["models_meta"] = {key: {"dir": eval_dir}}
    data["sample_index"] = {s["sample_id"]: s for s in data["samples"]}
    with (
        mock.patch.object(v, "get_fresh_data", return_value=data),
        mock.patch.object(
            v, "_build_three_way_rows", return_value=[]
        ) as build_rows,
    ):
      response = v.app.test_client().get(f"/db-diff/00001_abc?model={key}")
    return response, build_rows

  def test_reads_newest_timestamped_result(self):
    response, build_rows = self._serve({
        "00001_abc.20260903_101018_609718-d776c77f.json": "older-run-diff",
        "00001_abc.20261020_140200_540042-f368f791.json": "newer-run-diff",
    })

    self.assertEqual(response.status_code, 200)
    # Arguments: initial, gold_final_db_state, final, db_diff, gold_db_diff.
    self.assertEqual(build_rows.call_args.args[3], "newer-run-diff")

  def test_missing_result_is_404(self):
    response, build_rows = self._serve(
        {"00002_other.20261020_140200_540042-f368f791.json": "x"}
    )

    self.assertEqual(response.status_code, 404)
    build_rows.assert_not_called()


class TestIncompleteRun(unittest.TestCase):
  """A run with unscored cases opens from its result files, read-only."""

  def setUp(self):
    from multiverse.results.accounting import OUTCOME_SCHEMA_VERSION

    directory = tempfile.TemporaryDirectory()
    self.addCleanup(directory.cleanup)
    self.eval_dir = os.path.join(directory.name, "run")
    os.makedirs(self.eval_dir)
    patches = (
        mock.patch.dict(
            os.environ,
            {
                "MULTIVERSE_VIEWER_CACHE_DIR": os.path.join(
                    directory.name, "cache"
                )
            },
        ),
        mock.patch.object(v, "EVAL_DIRS", [self.eval_dir]),
        mock.patch.object(v, "REGENERATE_CSV", False),
    )
    for patch in patches:
      patch.start()
      self.addCleanup(patch.stop)
    result = {
        "sample_id": "00001_scored",
        "model_name": "model",
        "query": "Scored task",
        "trajectory": [{"type": "ai", "data": {"content": "done"}}],
        "final_assertion_verdict": True,
        "verifier_dblevel_output_text": "Verdict: Yes",
        "verifier_dblevel_verdict": True,
        "termination_reason": "completed",
    }
    with open(os.path.join(self.eval_dir, "00001_scored.json"), "w") as output:
      json.dump(result, output)
    self.report_path = os.path.join(
        self.eval_dir, "outcome_report.20261128_000000_000000-aaaaaaaa.json"
    )
    self.report = {
        "schema_version": OUTCOME_SCHEMA_VERSION,
        "publication_gate_passed": False,
        "attempted": 2,
        "scored": 1,
        "cases": [
            {
                "sample_id": "00001_scored",
                "model_dir": "model",
                "category": "scored",
            },
            {
                "sample_id": "00002_lost",
                "model_dir": "model",
                "category": "unresolved",
            },
        ],
    }
    self.write_report()

  def write_report(self):
    with open(self.report_path, "w") as output:
      json.dump(self.report, output)

  def test_run_opens_and_nothing_is_written(self):
    before = sorted(os.listdir(self.eval_dir))

    data = v._load_combined()

    self.assertEqual(sorted(os.listdir(self.eval_dir)), before)
    samples = {sample["sample_id"]: sample for sample in data["samples"]}
    self.assertEqual(list(samples), ["00001_scored", "00002_lost"])
    self.assertFalse(samples["00001_scored"]["models"]["model"]["skipped"])
    self.assertIs(
        data["csv_summary"]["00001_scored"]["model"]["final_assertion_verdict"],
        True,
    )

  def test_the_records_of_the_run_are_not_cases(self):
    # The run keeps its records in the folder of its result files. Those with
    # a timestamp have the form `<name>.<run_ts>.json` of a result file.
    run_ts = "20261128_000000_000000-aaaaaaaa"
    for record in (
        "run_metadata.json",
        f"run_metadata.{run_ts}.json",
        "scoring_disagreements.json",
        f"skip_report.{run_ts}.md",
        "run_metadata.lock",
    ):
      with open(os.path.join(self.eval_dir, record), "w") as output:
        output.write("{}")
    skills = os.path.join(self.eval_dir, "hermes_skills")
    os.makedirs(skills)
    with open(
        os.path.join(skills, f"00003_skill.{run_ts}.json"), "w"
    ) as output:
      json.dump({"sample_id": "00003_skill", "model_name": "model"}, output)

    data = v._load_combined()

    self.assertEqual(
        [sample["sample_id"] for sample in data["samples"]],
        ["00001_scored", "00002_lost"],
    )
    # The run is one column, under the model that its result file names.
    self.assertEqual(
        {key: meta["model_name"] for key, meta in data["models_meta"].items()},
        {"model": "model"},
    )

  def test_case_without_result_file_is_shown_as_an_error(self):
    data = v._load_combined()

    lost = {sample["sample_id"]: sample for sample in data["samples"]}[
        "00002_lost"
    ]["models"]["model"]
    self.assertTrue(lost["skipped"])
    self.assertNotIn("not_run", lost)
    self.assertIn("No result file was written", lost["skip_reason"])
    self.assertIn("unresolved", lost["skip_reason"])
    self.assertEqual(
        data["incomplete_runs"],
        {
            "run": {
                "outcome_report": os.path.basename(self.report_path),
                "attempted": 2,
                "scored": 1,
                "cases_without_result_file": [
                    {"sample_id": "00002_lost", "model_dir": "model"}
                ],
                "cases_not_run": 0,
            }
        },
    )

  def test_case_the_run_has_not_finished_is_not_an_error(self):
    for reason in (
        "evaluation_in_progress",
        "evaluation_interrupted",
        "evaluation_interrupted_cleanup_failed",
    ):
      with self.subTest(reason=reason):
        self.report["cases"][1]["reason"] = reason
        self.write_report()

        data = v._load_combined()

        waiting = {sample["sample_id"]: sample for sample in data["samples"]}[
            "00002_lost"
        ]["models"]["model"]
        self.assertEqual(waiting["not_run"], reason)
        self.assertFalse(waiting["skipped"])
        self.assertNotIn("skip_reason", waiting)
        self.assertEqual(data["incomplete_runs"]["run"]["cases_not_run"], 1)

  def test_data_route_says_which_cases_the_run_has_not_finished(self):
    self.report["cases"][1]["reason"] = "evaluation_in_progress"
    self.write_report()

    with mock.patch.dict(v._data_cache, {"key": None, "data": None}):
      payload = v.app.test_client().get("/api/data").get_json()

    models = {
        sample["sample_id"]: sample["models"]["model"]
        for sample in payload["samples"]
    }
    self.assertEqual(models["00002_lost"]["not_run"], "evaluation_in_progress")
    self.assertFalse(models["00002_lost"]["skipped"])
    self.assertIsNone(models["00001_scored"]["not_run"])

  def test_case_without_result_file_shows_the_query_of_its_task_file(self):
    task_dir = os.path.join(os.path.dirname(self.eval_dir), "tasks")
    os.makedirs(task_dir)
    for sample_id, query in (
        ("00001_scored", "Query of the task file"),
        ("00002_lost", "Lost task"),
    ):
      with open(os.path.join(task_dir, f"{sample_id}.json"), "w") as output:
        json.dump(
            {
                "sample_id": sample_id,
                "user_simulation_metadata": {
                    "query": query,
                    "expected_outcome": f"Approach for {sample_id}",
                },
            },
            output,
        )
    with open(os.path.join(self.eval_dir, "run_metadata.json"), "w") as output:
      json.dump({"dataset_sample_dir": task_dir}, output)
    for cache in (v._sample_dir_cache, v._sample_properties_cache):
      patch = mock.patch.dict(cache, {}, clear=True)
      patch.start()
      self.addCleanup(patch.stop)

    data = v._load_combined()

    samples = {sample["sample_id"]: sample for sample in data["samples"]}
    self.assertEqual(samples["00002_lost"]["query"], "Lost task")
    self.assertEqual(
        samples["00002_lost"]["case_description"], "Approach for 00002_lost"
    )
    # What a result file records is kept.
    self.assertEqual(samples["00001_scored"]["query"], "Scored task")

  def test_multi_turn_task_shows_its_user_goals_from_the_task_file(self):
    goals = [{
        "goal": "Get the deck assembled.",
        "hidden_information": {"Deck title": "T-2 Status Check"},
    }]
    task_dir = os.path.join(os.path.dirname(self.eval_dir), "tasks")
    os.makedirs(task_dir)
    with open(os.path.join(task_dir, "00002_lost.json"), "w") as output:
      json.dump(
          {
              "sample_id": "00002_lost",
              "user_simulation_metadata": {"query": "Q", "user_goals": goals},
          },
          output,
      )
    with open(os.path.join(self.eval_dir, "run_metadata.json"), "w") as output:
      json.dump({"dataset_sample_dir": task_dir}, output)
    for cache in (v._sample_dir_cache, v._sample_properties_cache):
      patch = mock.patch.dict(cache, {}, clear=True)
      patch.start()
      self.addCleanup(patch.stop)

    with mock.patch.dict(v._data_cache, {"key": None, "data": None}):
      detail = v.app.test_client().get("/api/sample/00002_lost").get_json()
      scored = v.app.test_client().get("/api/sample/00001_scored").get_json()

    self.assertEqual(detail["user_goals"], goals)
    # A task without goals, or without a task file, has none.
    self.assertNotIn("user_goals", scored)

  def test_user_goals_text_of_a_result_file_reaches_the_sample(self):
    path = os.path.join(self.eval_dir, "00001_scored.json")
    with open(path) as source:
      result = json.load(source)
    result["multiturn_info"] = "Get the deck assembled.\nDeck title: T-2"
    with open(path, "w") as output:
      json.dump(result, output)

    with mock.patch.dict(v._data_cache, {"key": None, "data": None}):
      detail = v.app.test_client().get("/api/sample/00001_scored").get_json()

    self.assertEqual(
        detail["multiturn_info"], "Get the deck assembled.\nDeck title: T-2"
    )

  def test_data_route_names_the_default_verifier_model(self):
    from multiverse_cli.release import DEFAULT_VERIFIER_MODEL

    with mock.patch.dict(v._data_cache, {"key": None, "data": None}):
      payload = v.app.test_client().get("/api/data").get_json()

    self.assertEqual(payload["default_verifier_model"], DEFAULT_VERIFIER_MODEL)

  def test_data_route_answers_and_names_the_incomplete_run(self):
    with mock.patch.dict(v._data_cache, {"key": None, "data": None}):
      response = v.app.test_client().get("/api/data")

    self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
    payload = response.get_json()
    self.assertEqual(payload["incomplete_runs"]["run"]["scored"], 1)
    self.assertEqual(len(payload["samples"]), 2)

  def test_other_gate_failures_still_stop_the_viewer(self):
    self.report["schema_version"] = -1
    self.write_report()

    with self.assertRaisesRegex(RuntimeError, "unsupported schema"):
      v._load_combined()

  def test_run_that_has_not_started_is_named_and_loads_nothing(self):
    later = os.path.join(os.path.dirname(self.eval_dir), "later")
    with mock.patch.object(v, "EVAL_DIRS", [self.eval_dir, later]):
      data = v._load_combined()
      with mock.patch.dict(v._data_cache, {"key": None, "data": None}):
        payload = v.app.test_client().get("/api/data").get_json()

    self.assertEqual(data["not_started_runs"], ["later"])
    self.assertEqual(list(data["evals_meta"]), ["run"])
    self.assertEqual(payload["not_started_runs"], ["later"])
    self.assertEqual(payload["eval_names"], ["run", "later"])
    # An empty folder is a run that has not started either.
    os.makedirs(later)
    with mock.patch.object(v, "EVAL_DIRS", [self.eval_dir, later]):
      self.assertEqual(v._load_combined()["not_started_runs"], ["later"])

  def test_each_task_names_the_runs_that_include_it(self):
    data = v._load_combined()

    self.assertEqual(
        {sample["sample_id"]: sample["runs"] for sample in data["samples"]},
        {"00001_scored": ["run"], "00002_lost": ["run"]},
    )


class TestRunsOfEachTask(unittest.TestCase):
  """A column owes a result only for the tasks of its run."""

  def test_runs_on_different_task_sets_do_not_include_each_other(self):
    runs = v._runs_of_each_task(
        {"st": {"a", "b"}, "mt": {"c"}},
        {"st": {"a", "b"}, "mt": {"c"}},
    )

    self.assertEqual(runs, {"a": ["st"], "b": ["st"], "c": ["mt"]})

  def test_declared_task_without_a_result_belongs_to_its_run(self):
    runs = v._runs_of_each_task(
        {"first": {"a", "b"}, "second": {"a", "b"}},
        {"first": {"a", "b"}, "second": {"a"}},
    )

    self.assertEqual(runs, {"a": ["first", "second"], "b": ["first", "second"]})

  def test_run_without_a_task_list_shares_the_tasks_of_an_overlapping_run(self):
    runs = v._runs_of_each_task(
        {},
        {"first": {"a", "b"}, "second": {"a"}, "other": {"z"}},
    )

    self.assertEqual(
        runs,
        {"a": ["first", "second"], "b": ["first", "second"], "z": ["other"]},
    )

  def test_declared_task_list_is_not_widened_by_an_overlapping_run(self):
    runs = v._runs_of_each_task(
        {"subset": {"a"}},
        {"all": {"a", "b"}, "subset": {"a"}},
    )

    self.assertEqual(runs, {"a": ["all", "subset"], "b": ["all"]})


class TestViewerAddress(unittest.TestCase):

  def _run_main(self, *arguments):
    with (
        tempfile.TemporaryDirectory() as directory,
        mock.patch.object(sys, "argv", ["viewer", directory, *arguments]),
        mock.patch.object(v.app, "run") as run,
        mock.patch.object(v, "EVAL_DIRS", []),
    ):
      with open(os.path.join(directory, "run_metadata.json"), "w") as output:
        output.write("{}")
      v.main()
    return run.call_args.kwargs

  def test_listens_on_this_machine_only_by_default(self):
    self.assertEqual(self._run_main()["host"], "127.0.0.1")

  def test_host_option_is_passed_to_the_server(self):
    self.assertEqual(self._run_main("--host", "0.0.0.0")["host"], "0.0.0.0")


class TestRunsNamedBeforeTheyStart(unittest.TestCase):

  def _main(self, make_started, joined_by_comma=False):
    with tempfile.TemporaryDirectory() as directory:
      started = os.path.join(directory, "started")
      later = os.path.join(directory, "later")
      if make_started:
        os.makedirs(started)
        with open(os.path.join(started, "run_metadata.json"), "w") as output:
          output.write("{}")
      named = [f"{started},{later}"] if joined_by_comma else [started, later]
      with (
          mock.patch.object(sys, "argv", ["viewer", *named]),
          mock.patch.object(v.app, "run") as run,
          mock.patch.object(v, "EVAL_DIRS", []),
      ):
        v.main()
        return v.EVAL_DIRS, run.called

  def test_run_without_results_is_kept_next_to_a_run_that_has_them(self):
    eval_dirs, served = self._main(make_started=True)

    self.assertEqual(
        [os.path.basename(path) for path in eval_dirs], ["started", "later"]
    )
    self.assertTrue(served)

  def test_viewer_stops_when_no_named_run_has_results(self):
    with self.assertRaises(SystemExit):
      self._main(make_started=False)

  def test_names_joined_by_a_comma_are_one_name_and_the_viewer_says_so(self):
    output = io.StringIO()
    with (
        contextlib.redirect_stdout(output),
        self.assertRaises(SystemExit),
    ):
      self._main(make_started=True, joined_by_comma=True)

    self.assertIn("Separate several evaluations with spaces", output.getvalue())


class TestGroupsOfRuns(unittest.TestCase):
  """The task settings of an evaluation are runs in the folder of its name."""

  def setUp(self):
    temporary = tempfile.TemporaryDirectory()
    self.addCleanup(temporary.cleanup)
    self.directory = os.path.realpath(temporary.name)
    self.results = os.path.join(self.directory, "output", "results")
    os.makedirs(self.results)
    patches = (
        mock.patch.dict(
            os.environ,
            {
                "MULTIVERSE_VIEWER_CACHE_DIR": os.path.join(
                    self.directory, "cache"
                )
            },
        ),
        mock.patch.object(multiverse_config, "RESULTS_DIR", self.results),
        mock.patch.object(v, "EVAL_DIRS", []),
        mock.patch.object(v, "REGENERATE_CSV", False),
        mock.patch.dict(v._data_cache, {"key": None, "data": None}),
    )
    for patch in patches:
      patch.start()
      self.addCleanup(patch.stop)
    # An evaluation that has finished ST, is running IF, and has not started
    # MT and MTIF; and a run in a folder of its own.
    self.write_run("my-model/ST", "00001_st")
    self.write_run("my-model/IF", "00001_if")
    self.write_run("flat-ST", "00001_flat")

  def write_run(self, name, sample_id):
    """Write a started run with one scored case under the results directory."""
    run_dir = os.path.join(self.results, name)
    os.makedirs(run_dir)
    with open(os.path.join(run_dir, "run_metadata.json"), "w") as output:
      json.dump({"eval_name": name}, output)
    result = {
        "sample_id": sample_id,
        "model_name": "model",
        "query": "A task",
        "trajectory": [{"type": "ai", "data": {"content": "done"}}],
        "final_assertion_verdict": True,
        "verifier_dblevel_output_text": "Verdict: Yes",
        "verifier_dblevel_verdict": True,
        "termination_reason": "completed",
    }
    path = os.path.join(run_dir, f"{sample_id}.json")
    with open(path, "w") as output:
      json.dump(result, output)
    return run_dir

  def view(self, *names):
    """Run the viewer's command on names; return its folders and its output."""
    output = io.StringIO()
    with (
        mock.patch.object(sys, "argv", ["viewer", *names]),
        mock.patch.object(v.app, "run") as run,
        contextlib.redirect_stdout(output),
    ):
      v.main()
    self.assertTrue(run.called)
    return v.EVAL_DIRS, output.getvalue()

  def folders(self, *names):
    return [os.path.join(self.results, name) for name in names]

  def test_output_selects_the_named_run_over_a_working_directory(self):
    with contextlib.chdir(self.directory):
      os.mkdir("flat-ST")
      folders, _ = self.view("flat-ST", "--output", "output")
    self.assertEqual(folders, self.folders("flat-ST"))

  def test_live_viewer_waits_under_output_even_if_another_local_run_exists(
      self,
  ):
    with contextlib.chdir(self.directory):
      os.mkdir("future")
      with open("future/run_metadata.json", "w") as metadata:
        metadata.write("{}")
      folders, _ = self.view("future", "--output", "output", "--await_runs")
    self.assertEqual(folders, self.folders("future"))

  def test_group_name_stands_for_its_settings_in_their_order(self):
    eval_dirs, printed = self.view("my-model")

    self.assertEqual(
        eval_dirs,
        self.folders(
            "my-model/ST", "my-model/IF", "my-model/MT", "my-model/MTIF"
        ),
    )
    # A setting without a folder is a run that has not started, as a named
    # run without a folder is.
    for setting in ("MT", "MTIF"):
      self.assertIn(
          "Not started yet:"
          f" {os.path.join(self.results, 'my-model', setting)} has no results.",
          printed,
      )
    self.assertEqual(printed.count("Not started yet:"), 2)

  def test_settings_of_a_group_are_shown_under_their_names(self):
    self.view("my-model")

    data = v._load_combined()
    payload = v.app.test_client().get("/api/data").get_json()

    self.assertEqual(data["not_started_runs"], ["my-model/MT", "my-model/MTIF"])
    self.assertEqual(list(data["evals_meta"]), ["my-model/ST", "my-model/IF"])
    self.assertEqual(
        payload["eval_names"],
        ["my-model/ST", "my-model/IF", "my-model/MT", "my-model/MTIF"],
    )
    self.assertEqual(
        payload["eval_name"],
        "my-model/ST, my-model/IF, my-model/MT, my-model/MTIF",
    )
    self.assertEqual(
        payload["not_started_runs"], ["my-model/MT", "my-model/MTIF"]
    )
    # Each run is one column: the model of its results in that run.
    self.assertEqual(
        payload["models_meta"],
        {
            "model · my-model/ST": {
                "eval_name": "my-model/ST",
                "model_name": "model",
            },
            "model · my-model/IF": {
                "eval_name": "my-model/IF",
                "model_name": "model",
            },
        },
    )
    self.assertEqual(
        {
            sample["sample_id"]: list(sample["models"])
            for sample in payload["samples"]
        },
        {
            "00001_st": ["model · my-model/ST"],
            "00001_if": ["model · my-model/IF"],
        },
    )
    self.assertEqual(
        {sample["sample_id"]: sample["runs"] for sample in payload["samples"]},
        {"00001_st": ["my-model/ST"], "00001_if": ["my-model/IF"]},
    )
    # The summary of each setting was written into its own folder.
    for setting in ("ST", "IF"):
      self.assertTrue(
          os.path.isfile(
              os.path.join(
                  self.results, "my-model", setting, "result_summary.csv"
              )
          )
      )
    self.assertEqual(
        sorted(os.listdir(os.path.join(self.results, "my-model"))),
        ["IF", "ST"],
    )

  def test_evaluation_of_one_setting_opens_by_its_name(self):
    """`multiverse eval --settings ST --eval_name debug-run` saves the run as
    `debug-run/ST`, and `multiverse view debug-run` opens it."""
    self.write_run("debug-run/ST", "00001_debug")

    eval_dirs, _ = self.view("debug-run")
    data = v._load_combined()

    self.assertEqual(
        eval_dirs,
        self.folders(
            "debug-run/ST", "debug-run/IF", "debug-run/MT", "debug-run/MTIF"
        ),
    )
    self.assertEqual(list(data["evals_meta"]), ["debug-run/ST"])
    self.assertEqual(
        [sample["sample_id"] for sample in data["samples"]], ["00001_debug"]
    )
    # The settings the evaluation did not run are shown as not started.
    self.assertEqual(
        data["not_started_runs"],
        ["debug-run/IF", "debug-run/MT", "debug-run/MTIF"],
    )
    # Named with its setting, the run is shown alone.
    self.assertEqual(self.view("debug-run/ST")[0], self.folders("debug-run/ST"))
    self.assertEqual(v._load_combined()["not_started_runs"], [])

  def test_group_path_stands_for_its_settings(self):
    group = os.path.join(self.results, "my-model")
    expected = self.folders(
        "my-model/ST", "my-model/IF", "my-model/MT", "my-model/MTIF"
    )

    self.assertEqual(self.view(group)[0], expected)
    self.assertEqual(self.view(group + os.sep)[0], expected)
    # A relative path, from the folder that holds `output`, is made absolute.
    with contextlib.chdir(self.directory):
      eval_dirs, _ = self.view("output/results/my-model")
    self.assertEqual(eval_dirs, expected)
    # The settings keep the name of their group when they are given by path.
    with contextlib.chdir(self.directory):
      names = [v._eval_name_of(base_dir) for base_dir in eval_dirs]
    self.assertEqual(
        names, ["my-model/ST", "my-model/IF", "my-model/MT", "my-model/MTIF"]
    )

  def test_run_names_of_one_and_of_two_components(self):
    self.assertEqual(
        self.view("my-model/IF", "flat-ST")[0],
        self.folders("my-model/IF", "flat-ST"),
    )
    # A setting that has not started is named next to one that has.
    eval_dirs, printed = self.view("my-model/ST", "my-model/MT")
    self.assertEqual(eval_dirs, self.folders("my-model/ST", "my-model/MT"))
    self.assertIn("Not started yet:", printed)
    self.assertEqual(v._load_combined()["not_started_runs"], ["my-model/MT"])

  def test_run_folders_are_given_by_path_as_before(self):
    flat = os.path.join(self.results, "flat-ST")
    setting = os.path.join(self.results, "my-model", "ST")

    eval_dirs, _ = self.view(flat, setting)

    self.assertEqual(eval_dirs, [flat, setting])
    self.assertEqual(
        [v._eval_name_of(base_dir) for base_dir in eval_dirs],
        ["flat-ST", "my-model/ST"],
    )

  def test_a_flat_name_is_not_expanded_from_its_prefix(self):
    """`flat` names the folder `flat` only, which does not exist."""
    for name in ("flat", "my-model-ST"):
      with self.subTest(name=name):
        output = io.StringIO()
        with (
            mock.patch.object(sys, "argv", ["viewer", name]),
            mock.patch.object(v.app, "run") as run,
            contextlib.redirect_stdout(output),
            self.assertRaises(SystemExit) as stopped,
        ):
          v.main()
        self.assertEqual(stopped.exception.code, 1)
        self.assertFalse(run.called)
        # The message names the folder that was looked for.
        self.assertIn(
            "Error: Directory not found or empty at"
            f" {os.path.join(self.results, name)}",
            output.getvalue(),
        )

  def test_the_viewer_of_an_evaluation_serves_before_any_run_started(self):
    # `multiverse eval` starts the viewer of its evaluation before the first
    # result exists, and names the evaluation itself.
    output = io.StringIO()
    with (
        mock.patch.object(
            sys, "argv", ["viewer", "not-started-yet", "--await_runs"]
        ),
        mock.patch.object(v.app, "run") as run,
        mock.patch.object(v, "EVAL_DIRS", []),
        contextlib.redirect_stdout(output),
    ):
      v.main()
      served = list(v.EVAL_DIRS)

    self.assertTrue(run.called)
    self.assertEqual(served, [os.path.join(self.results, "not-started-yet")])
    self.assertNotIn("Error", output.getvalue())

    for names in (("my-model/MT",), ("no-such-model/ST", "no-such-model")):
      with self.subTest(names=names):
        output = io.StringIO()
        with (
            mock.patch.object(sys, "argv", ["viewer", *names]),
            mock.patch.object(v.app, "run"),
            contextlib.redirect_stdout(output),
            self.assertRaises(SystemExit),
        ):
          v.main()
        for name in names:
          self.assertIn(
              f"at {os.path.join(self.results, *name.split('/'))}",
              output.getvalue(),
          )

  def test_folder_without_a_started_setting_is_not_a_group(self):
    # The folder of a setting exists, and no run has written into it.
    os.makedirs(os.path.join(self.results, "empty-group", "ST"))

    eval_dirs, _ = self.view("empty-group", "flat-ST")

    self.assertEqual(eval_dirs, self.folders("empty-group", "flat-ST"))
    # It is read as one run without results, and nothing is written into it.
    data = v.get_fresh_data()
    self.assertEqual(
        [sample["sample_id"] for sample in data["samples"]], ["00001_flat"]
    )
    self.assertEqual(
        os.listdir(os.path.join(self.results, "empty-group")), ["ST"]
    )
    # Once the setting has started, the folder is the group of its settings.
    shutil.rmtree(os.path.join(self.results, "empty-group", "ST"))
    self.write_run("empty-group/ST", "00001_started")
    data = v.get_fresh_data()
    self.assertEqual(
        data["eval_names"],
        [
            "empty-group/ST",
            "empty-group/IF",
            "empty-group/MT",
            "empty-group/MTIF",
            "flat-ST",
        ],
    )
    self.assertEqual(
        [sample["sample_id"] for sample in data["samples"]],
        ["00001_flat", "00001_started"],
    )

  def test_name_with_a_separator_at_its_end_is_still_a_name(self):
    """A shell completes the name of a folder with a separator."""
    self.assertEqual(
        self.view("my-model/")[0],
        self.folders(
            "my-model/ST", "my-model/IF", "my-model/MT", "my-model/MTIF"
        ),
    )
    self.assertEqual(
        self.view("my-model/ST/", "flat-ST/")[0],
        self.folders("my-model/ST", "flat-ST"),
    )

  def test_folder_named_twice_is_shown_once(self):
    eval_dirs, _ = self.view("my-model", "my-model/ST", "flat-ST", "flat-ST")

    self.assertEqual(
        eval_dirs,
        self.folders(
            "my-model/ST",
            "my-model/IF",
            "my-model/MT",
            "my-model/MTIF",
            "flat-ST",
        ),
    )
    self.assertEqual(
        v.get_fresh_data()["eval_names"],
        [
            "my-model/ST",
            "my-model/IF",
            "my-model/MT",
            "my-model/MTIF",
            "flat-ST",
        ],
    )

  def test_name_given_before_its_evaluation_started_becomes_its_settings(self):
    eval_dirs, printed = self.view("flat-ST", "later")
    self.assertEqual(eval_dirs, self.folders("flat-ST", "later"))
    self.assertIn("Not started yet:", printed)
    first = v.get_fresh_data()
    self.assertEqual(first["not_started_runs"], ["later"])
    self.assertEqual(first["eval_names"], ["flat-ST", "later"])

    # The evaluation starts: its first setting is saved in the named folder.
    self.write_run("later/ST", "00001_later")
    second = v.get_fresh_data()

    self.assertEqual(
        v.EVAL_DIRS,
        self.folders(
            "flat-ST", "later/ST", "later/IF", "later/MT", "later/MTIF"
        ),
    )
    self.assertEqual(
        second["eval_names"],
        ["flat-ST", "later/ST", "later/IF", "later/MT", "later/MTIF"],
    )
    self.assertEqual(
        second["not_started_runs"], ["later/IF", "later/MT", "later/MTIF"]
    )
    self.assertEqual(list(second["evals_meta"]), ["flat-ST", "later/ST"])
    self.assertEqual(
        [sample["sample_id"] for sample in second["samples"]],
        ["00001_flat", "00001_later"],
    )

  def test_incomplete_setting_is_named_with_its_group(self):
    from multiverse.results.accounting import OUTCOME_SCHEMA_VERSION

    report = {
        "schema_version": OUTCOME_SCHEMA_VERSION,
        "publication_gate_passed": False,
        "attempted": 2,
        "scored": 1,
        "cases": [
            {"sample_id": "00001_if", "model_dir": "model", "category": "s"},
            {
                "sample_id": "00002_lost",
                "model_dir": "model",
                "category": "unresolved",
            },
        ],
    }
    path = os.path.join(
        self.results,
        "my-model",
        "IF",
        "outcome_report.20261128_000000_000000-aaaaaaaa.json",
    )
    with open(path, "w") as output:
      json.dump(report, output)
    self.view("my-model")
    output = io.StringIO()

    with contextlib.redirect_stdout(output):
      data = v._load_combined()

    self.assertEqual(list(data["incomplete_runs"]), ["my-model/IF"])
    self.assertIn(
        "[incomplete run] my-model/IF: 1 of 2 cases scored", output.getvalue()
    )


if __name__ == "__main__":
  unittest.main()


class TestTimeLeft(unittest.TestCase):
  """The time an evaluation needs for its cases left, from its pace so far."""

  START = 1_800_000_000  # an instant, in seconds since the epoch

  def _setting(self, group, setting, cases, done, per_case, command):
    folder = os.path.join(group, setting)
    os.makedirs(folder)
    run_ts = "20261129_160348_733985-9f7a50d8"
    started = self._started()
    with open(os.path.join(folder, "run_metadata.json"), "w") as f:
      json.dump(
          {
              "declared_case_count": cases,
              "command": command,
              "runs": [{"run_ts": run_ts, "timestamp": started}],
          },
          f,
      )
    for index in range(done):
      path = os.path.join(folder, f"{index:05d}_case{index}.{run_ts}.json")
      with open(path, "w") as f:
        f.write("{}")
      finished = self.START + per_case * (index + 1)
      os.utime(path, (finished, finished))

  def _started(self):
    return datetime.datetime.fromtimestamp(
        self.START, datetime.timezone.utc
    ).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

  def _estimate(self, group):
    dirs = v._expand_groups([group])
    meta = {
        v._eval_name_of(d): v._read_run_metadata(d)
        for d in dirs
        if v._run_started(d)
    }
    return v._time_left(dirs, meta)

  def test_each_setting_at_its_own_pace_and_a_later_one_at_its_kind(self):
    with tempfile.TemporaryDirectory() as root:
      group = os.path.join(root, "demo")
      command = "uv run multiverse eval --eval_name demo --settings ST MT MTIF"
      self._setting(group, "ST", cases=2, done=2, per_case=60, command=command)
      self._setting(group, "MT", cases=4, done=2, per_case=120, command=command)

      # MT: 2 cases left at 120 s. MTIF has not started: as many cases as MT,
      # at its pace. IF is not in the command.
      self.assertEqual(
          self._estimate(group),
          {
              "demo/MT": {
                  "seconds": 720,
                  "cases": 6,
                  "total": 10,
                  # The start of the evaluation's first invocation.
                  "started_at": self._started(),
              }
          },
      )

  def test_no_estimate_without_a_finished_case_to_measure(self):
    with tempfile.TemporaryDirectory() as root:
      group = os.path.join(root, "demo")
      self._setting(
          group,
          "ST",
          cases=3,
          done=0,
          per_case=60,
          command="uv run multiverse eval --eval_name demo",
      )

      self.assertEqual(self._estimate(group), {})

  def test_a_finished_evaluation_has_no_estimate(self):
    with tempfile.TemporaryDirectory() as root:
      group = os.path.join(root, "demo")
      command = "uv run multiverse eval --eval_name demo --settings ST"
      self._setting(group, "ST", cases=2, done=2, per_case=60, command=command)

      self.assertEqual(self._estimate(group), {})
