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

"""Tests for multiverse.leaderboard.submission_format."""

import ast
import copy
import io
import itertools
import json
from pathlib import Path
import random
import sys
import tarfile
import time

import pytest

from multiverse.leaderboard import submission_format as fmt
from tests.unittests.multiverse.leaderboard import builders

REFERENCE = builders.REFERENCE
PASS, FAIL, NOT_APPLICABLE = "pass", "fail", "not_applicable"
# Tasks by the verifiers that apply to them.
ST_TASK = builders.task_with("ST", ["dblevel"])
ST_FINAL_RESPONSE_TASK = builders.task_with("ST", ["dblevel", "final_response"])
IF_TASK = builders.task_with("IF", ["dblevel", "final_response", "instruction"])
MT_TASK = builders.task_with("MT", ["dblevel"])


def only(errors):
  """Return the one error of a check that must report exactly one."""
  assert len(errors) == 1, errors
  return errors[0]


def submission_errors(document, **options):
  return fmt.check_submission(document, REFERENCE, **options)


def recount(document):
  """Make the counts follow the tasks, so a test breaks one rule only."""
  document["summary"] = fmt.summary_of(document["tasks"])
  document["run"]["action_model_behavior"][0]["tasks"] = len(document["tasks"])


def archive_errors(document, members, folder, **options):
  path = builders.with_archive(document, members, folder)
  with open(path, "rb") as handle:
    return fmt.check_archive(document, handle, REFERENCE, **options)


def read(data, entry_id="entry"):
  return list(fmt.read_archive(io.BytesIO(data), entry_id))


# ---------------------------------------------------------------------------
# The module itself, and the identifiers.
# ---------------------------------------------------------------------------


def test_the_module_imports_only_the_standard_library():
  # A copy of this file is kept in the leaderboard repository, which has
  # neither the rest of this code nor its dependencies.
  tree = ast.parse(Path(fmt.__file__).read_text(encoding="utf-8"))
  imported = set()
  for node in ast.walk(tree):
    if isinstance(node, ast.Import):
      imported.update(alias.name.split(".")[0] for alias in node.names)
    elif isinstance(node, ast.ImportFrom):
      assert node.level == 0, "a relative import"
      imported.add(node.module.split(".")[0])

  assert imported
  assert imported <= set(sys.stdlib_module_names)


def test_the_identifiers_of_models_entries_and_tasks():
  assert fmt.model_id_of("Trial Model 3.5 (high)") == "trial_model_3_5_high"
  assert fmt.entry_id_of("trial_model", "hermes") == "trial_model-hermes"
  assert fmt.member_name("trial_model-bare", ST_TASK) == (
      f"trial_model-bare/{ST_TASK}.json"
  )
  assert fmt.task_id_of(f"00017_{ST_TASK}") == ST_TASK
  assert fmt.task_id_of(ST_TASK) is None
  assert fmt.task_id_of(f"00017_{ST_TASK}.v2") is None
  assert fmt.task_id_of(None) is None


def test_canonical_json_is_one_byte_form_per_value():
  first = fmt.canonical_json({"b": [1, 2], "a": "café"})
  second = fmt.canonical_json({"a": "café", "b": [1, 2]})

  # ASCII with sorted keys and no spaces; other characters are escapes.
  assert first == second == b'{"a":"caf\\u00e9","b":[1,2]}'
  assert json.loads(first) == {"a": "café", "b": [1, 2]}
  assert fmt.sha256_hex(b"") == (
      "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
  )


# ---------------------------------------------------------------------------
# The verdicts of one case.
# ---------------------------------------------------------------------------


def test_case_verdicts_of_a_scored_case():
  record = builders.result_record(IF_TASK)
  builders.set_verdict(record, "instruction", False)

  assert fmt.case_verdicts(record) == {
      "final_assertion": PASS,
      "dblevel": PASS,
      "final_response": PASS,
      "instruction": FAIL,
  }


def test_case_verdicts_names_the_verifiers_that_do_not_apply():
  record = builders.result_record(ST_TASK, final_assertion_verdict=False)

  assert fmt.case_verdicts(record) == {
      "final_assertion": FAIL,
      "dblevel": PASS,
      "final_response": NOT_APPLICABLE,
      "instruction": NOT_APPLICABLE,
  }


def test_a_unanimous_vote_and_a_vote_of_two_to_one_both_decide():
  record = builders.result_record(ST_TASK)
  builders.set_verdict(record, "dblevel", False, votes=[False, False, False])
  assert fmt.case_verdicts(record)["dblevel"] == FAIL

  builders.set_verdict(record, "dblevel", True, votes=[False, True, True])
  assert fmt.case_verdicts(record)["dblevel"] == PASS


def test_a_skipped_case_has_no_verdicts():
  record = builders.result_record(ST_TASK, skipped=True)

  with pytest.raises(fmt.SubmissionError, match="skipped"):
    fmt.case_verdicts(record)


@pytest.mark.parametrize("value", [None, "true", 1, "pass"])
def test_a_case_without_a_final_assertion_verdict_is_rejected(value):
  record = builders.result_record(ST_TASK, final_assertion_verdict=value)

  with pytest.raises(fmt.SubmissionError, match="final assertion"):
    fmt.case_verdicts(record)


def test_a_case_without_the_final_assertion_field_is_rejected():
  record = builders.result_record(ST_TASK)
  del record["final_assertion_verdict"]

  with pytest.raises(fmt.SubmissionError, match="final assertion"):
    fmt.case_verdicts(record)


def test_a_case_without_verifier_status_is_rejected():
  record = builders.result_record(ST_TASK)
  del record["verifier_dimension_status"]

  with pytest.raises(fmt.SubmissionError, match="no verifier status"):
    fmt.case_verdicts(record)


def test_a_verifier_with_status_error_has_no_verdict():
  record = builders.result_record(ST_TASK)
  record["verifier_dimension_status"]["dblevel"] = "error"
  del record["verifier_dblevel_verdict"]

  with pytest.raises(
      fmt.SubmissionError, match=r"dblevel has no verdict \(status 'error'\)"
  ):
    fmt.case_verdicts(record)


def test_a_scored_verifier_without_an_outcome_has_no_verdict():
  record = builders.result_record(IF_TASK)
  del record["verifier_final_response_verdict"]

  with pytest.raises(
      fmt.SubmissionError, match="final_response has no verdict"
  ):
    fmt.case_verdicts(record)


def test_a_verifier_missing_from_the_status_has_no_verdict():
  record = builders.result_record(IF_TASK)
  del record["verifier_dimension_status"]["instruction"]

  with pytest.raises(fmt.SubmissionError, match="instruction has no verdict"):
    fmt.case_verdicts(record)


@pytest.mark.parametrize("recorded", [True, False])
def test_a_verdict_that_differs_from_the_majority_of_its_votes_is_rejected(
    recorded,
):
  record = builders.result_record(IF_TASK)
  minority = [not recorded, not recorded, recorded]
  builders.set_verdict(record, "final_response", recorded, votes=minority)

  with pytest.raises(
      fmt.SubmissionError,
      match="final_response is not the majority of its votes",
  ):
    fmt.case_verdicts(record)


@pytest.mark.parametrize("recorded", [True, False])
@pytest.mark.parametrize("votes", [[True, False], [True, True, False, False]])
def test_a_tie_of_votes_supports_no_verdict(recorded, votes):
  record = builders.result_record(ST_TASK)
  builders.set_verdict(record, "dblevel", recorded, votes=votes)

  with pytest.raises(
      fmt.SubmissionError, match="dblevel is not the majority of its votes"
  ):
    fmt.case_verdicts(record)


@pytest.mark.parametrize("votes", [None, [], "three", [None, "vote", 3]])
def test_a_verdict_without_votes_is_rejected(votes):
  record = builders.result_record(ST_TASK, verifier_votes=votes)

  with pytest.raises(fmt.SubmissionError, match="majority of its votes"):
    fmt.case_verdicts(record)


def test_a_vote_without_a_verdict_is_not_a_vote():
  record = builders.result_record(ST_TASK)
  builders.set_verdict(record, "dblevel", True, votes=[True, None, "pass"])

  # One verdict among three passes is not the vote the leaderboard requires.
  assert fmt.verifier_vote_count(record, "dblevel") == 1


@pytest.mark.parametrize("outcome", [True, False])
def test_a_verifier_that_does_not_apply_must_not_have_a_verdict(outcome):
  record = builders.result_record(ST_TASK)
  record["verifier_final_response_verdict"] = outcome

  with pytest.raises(
      fmt.SubmissionError,
      match="final_response does not apply but has a verdict",
  ):
    fmt.case_verdicts(record)


def test_verifier_vote_count_counts_the_votes_of_one_verifier():
  record = builders.result_record(IF_TASK)
  builders.set_verdict(record, "instruction", True, votes=[True] * 5)

  assert fmt.verifier_vote_count(record, "dblevel") == 3
  assert fmt.verifier_vote_count(record, "instruction") == 5
  assert fmt.verifier_vote_count({"verifier_votes": None}, "dblevel") == 0
  assert (
      fmt.verifier_vote_count(builders.result_record(ST_TASK), "instruction")
      == 0
  )


# ---------------------------------------------------------------------------
# The pass rule.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "final, dblevel, final_response, instruction, expected",
    [
        (PASS, PASS, NOT_APPLICABLE, NOT_APPLICABLE, True),
        (PASS, PASS, PASS, NOT_APPLICABLE, True),
        (PASS, PASS, NOT_APPLICABLE, PASS, True),
        (PASS, PASS, PASS, PASS, True),
        (FAIL, PASS, PASS, PASS, False),
        (PASS, FAIL, PASS, PASS, False),
        (PASS, PASS, FAIL, PASS, False),
        (PASS, PASS, PASS, FAIL, False),
        (PASS, PASS, FAIL, NOT_APPLICABLE, False),
        (PASS, PASS, NOT_APPLICABLE, FAIL, False),
        (FAIL, FAIL, NOT_APPLICABLE, NOT_APPLICABLE, False),
        (FAIL, PASS, NOT_APPLICABLE, NOT_APPLICABLE, False),
        (PASS, FAIL, NOT_APPLICABLE, NOT_APPLICABLE, False),
        # A required check without a verdict is not a pass.
        (NOT_APPLICABLE, PASS, PASS, PASS, False),
        (PASS, NOT_APPLICABLE, PASS, PASS, False),
    ],
)
def test_case_passed(final, dblevel, final_response, instruction, expected):
  verdicts = {
      "final_assertion": final,
      "dblevel": dblevel,
      "final_response": final_response,
      "instruction": instruction,
  }

  assert fmt.case_passed(verdicts) is expected


def test_exactly_four_combinations_of_verdicts_pass():
  passing = {
      combination
      for combination in itertools.product(fmt.VERDICTS, repeat=4)
      if fmt.case_passed(dict(zip(fmt.CHECKS, combination)))
  }

  assert fmt.CHECKS == (
      "final_assertion",
      "dblevel",
      "final_response",
      "instruction",
  )
  assert passing == {
      (PASS, PASS, PASS, PASS),
      (PASS, PASS, PASS, NOT_APPLICABLE),
      (PASS, PASS, NOT_APPLICABLE, PASS),
      (PASS, PASS, NOT_APPLICABLE, NOT_APPLICABLE),
  }


def test_task_entry_is_the_score_file_entry_of_a_case():
  record = builders.result_record(IF_TASK)
  builders.set_verdict(record, "final_response", False)

  entry = fmt.task_entry(record, "IF", b"member bytes")

  assert entry == {
      "setting": "IF",
      "passed": False,
      "checks": {
          "final_assertion": PASS,
          "dblevel": PASS,
          "final_response": FAIL,
          "instruction": PASS,
      },
      "termination": "completed",
      "model_calls": 2,
      "tool_calls": 1,
      "turns": 1,
      "trajectory_sha256": fmt.sha256_hex(b"member bytes"),
  }
  # The order of the checks is part of the format.
  assert tuple(entry["checks"]) == fmt.CHECKS


def test_task_entry_has_no_count_where_the_result_file_has_none():
  record = builders.result_record(
      ST_TASK,
      termination_reason=None,
      number_of_model_calls=None,
      number_of_tool_calls=-1,
      number_of_turns=True,
  )

  entry = fmt.task_entry(record, "ST", b"")

  assert entry["termination"] == "unknown"
  assert entry["model_calls"] is None
  assert entry["tool_calls"] is None
  assert entry["turns"] is None


# ---------------------------------------------------------------------------
# The trajectory record: what an archive keeps of a result file.
# ---------------------------------------------------------------------------


def test_trajectory_record_drops_the_database_states_and_the_task_copies():
  record = builders.result_record(ST_TASK)
  dropped = {}

  kept = fmt.trajectory_record(record, ST_TASK, "ST", dropped)

  for field in (
      "initial_db_state",
      "final_db_state",
      "gold_final_db_state",
      "query",
      "case_description",
      "rubrics",
      "assertion_code",
      "multiverse_inference_identity",
      "multiverse_scoring_identity",
  ):
    assert field in record
    assert field not in kept
  assert set(kept) <= set(fmt.TRAJECTORY_FIELDS)
  assert kept["task_id"] == ST_TASK
  assert kept["setting"] == "ST"
  # The changes the agent made stay, as do the scores and the votes.
  for field in (
      "schema_version",
      "sample_id",
      "db_diff",
      "final_response_text",
      "agent_token_usage",
      "user_simulator_token_usage",
      "verifier_token_usage",
      "final_assertion_verdict",
      "verifier_dimension_status",
      "verifier_votes",
      "verifier_dblevel_verdict",
      "verifier_dblevel_output_text",
      "verifier_dblevel_majority_vote_verdict_representer",
      "verifier_model",
      "scored_at",
  ):
    assert kept[field] == record[field]
  assert dropped == {}


def test_trajectory_record_gives_the_task_and_setting_it_is_told():
  record = builders.result_record(ST_TASK)
  record.update(task_id="another-task", setting="MTIF")

  kept = fmt.trajectory_record(record, ST_TASK, "ST", {})

  assert (kept["task_id"], kept["setting"]) == (ST_TASK, "ST")


def test_trajectory_record_keeps_the_messages_without_provider_fields():
  record = builders.result_record(ST_TASK)
  dropped = {}

  kept = fmt.trajectory_record(record, ST_TASK, "ST", dropped)

  assert kept["trajectory"] == [
      {"type": "system", "data": {"content": "You are an assistant."}},
      {"type": "human", "data": {"content": "USER_QUERY: send the note"}},
      {
          "type": "ai",
          "data": {
              "content": [
                  # The signature of the reasoning block is a provider field.
                  {"type": "thinking", "thinking": "Plan."},
                  {"type": "text", "text": "Sending it."},
                  {
                      "type": "tool_use",
                      "id": "call_1",
                      "name": "mail_send",
                      "input": {"to": "ana@example.org"},
                  },
              ],
              # Without `signature`.
              "tool_calls": [{
                  "id": "call_1",
                  "name": "mail_send",
                  "args": {"to": "ana@example.org"},
              }],
              "usage_metadata": {
                  "input_tokens": 20,
                  "output_tokens": 8,
                  "total_tokens": 28,
              },
              "finish_reason": "tool_calls",
              # Without `terminal_outcome` and `gemini_replay`.
          },
      },
      {
          "type": "tool",
          "data": {
              "content": "{'sent': True}",
              "tool_call_id": "call_1",
              "name": "mail_send",
          },
      },
      {
          "type": "ai",
          "data": {
              "content": "The note is sent.",
              "usage_metadata": {
                  "input_tokens": 10,
                  "output_tokens": 4,
                  "total_tokens": 14,
              },
              "finish_reason": "stop",
              # Without `served_by`.
          },
      },
      # Without the trailing summary, which has no `type`.
  ]
  # Leaving out a provider field or the summary is not a loss to report.
  assert dropped == {}


def test_trajectory_record_does_not_change_the_result_file():
  record = builders.result_record(ST_TASK)
  before = copy.deepcopy(record)

  fmt.trajectory_record(record, ST_TASK, "ST", {})

  assert record == before


def test_trajectory_record_drops_and_counts_unknown_message_types():
  record = builders.result_record(ST_TASK)
  record["trajectory"] = [
      {"type": "system", "data": {"content": "s"}},
      {"type": "harness_event", "data": {"content": "compaction"}},
      {"type": "human", "data": {"content": "h"}},
      {"type": "harness_event", "data": {"content": "compaction"}},
      {"type": "developer", "data": {"content": "d"}},
      {"final_assertion_passed": True, "tool_call_results": []},
  ]
  dropped = {}

  kept = fmt.trajectory_record(record, ST_TASK, "ST", dropped)

  assert kept["trajectory"] == [
      {"type": "system", "data": {"content": "s"}},
      {"type": "human", "data": {"content": "h"}},
  ]
  assert dropped == {
      "message of type 'harness_event'": 2,
      "message of type 'developer'": 1,
  }


def test_trajectory_record_drops_and_counts_unknown_content_block_types():
  record = builders.result_record(ST_TASK)
  record["trajectory"] = [
      {
          "type": "ai",
          "data": {
              "content": [
                  {"type": "text", "text": "Look.", "annotations": ["a"]},
                  {"type": "image", "source": {"data": "aGk="}},
                  {"type": "redacted_thinking", "data": "opaque"},
                  {"type": "image", "source": {"data": "eW8="}},
                  "plain text",
              ]
          },
      },
  ]
  dropped = {}

  kept = fmt.trajectory_record(record, ST_TASK, "ST", dropped)

  assert kept["trajectory"] == [{
      "type": "ai",
      "data": {"content": [{"type": "text", "text": "Look."}, "plain text"]},
  }]
  assert dropped == {
      "content block of type 'image'": 2,
      "content block of type 'redacted_thinking'": 1,
  }


def test_trajectory_record_adds_to_the_counts_it_is_given():
  record = builders.result_record(ST_TASK)
  record["trajectory"] = [{"type": "harness_event", "data": {}}]
  dropped = {"message of type 'harness_event'": 4}

  fmt.trajectory_record(record, ST_TASK, "ST", dropped)
  fmt.trajectory_record(record, ST_TASK, "ST", dropped)

  assert dropped == {"message of type 'harness_event'": 6}


def test_trajectory_record_counts_a_message_without_data_as_dropped():
  record = builders.result_record(ST_TASK)
  record["trajectory"] = [{"type": "ai", "data": "not an object"}]
  dropped = {}

  kept = fmt.trajectory_record(record, ST_TASK, "ST", dropped)

  assert kept["trajectory"] == []
  assert dropped == {"message of type 'ai'": 1}


def test_trajectory_record_leaves_out_an_entry_that_is_not_a_message():
  record = builders.result_record(ST_TASK)
  record["trajectory"] = [
      "a line of text",
      {"type": "human", "data": {"content": "h"}},
      None,
  ]

  kept = fmt.trajectory_record(record, ST_TASK, "ST", {})

  assert kept["trajectory"] == [{"type": "human", "data": {"content": "h"}}]


@pytest.mark.parametrize("logs", [None, "text", {"type": "ai"}])
def test_trajectory_record_of_a_result_without_a_trajectory(logs):
  record = builders.result_record(ST_TASK, trajectory=logs)

  assert fmt.trajectory_record(record, ST_TASK, "ST", {})["trajectory"] == []


def test_a_trajectory_record_survives_its_byte_form():
  record = builders.result_record(IF_TASK)

  kept = fmt.trajectory_record(record, IF_TASK, "IF", {})

  assert json.loads(fmt.canonical_json(kept)) == kept


def kept_message(message):
  """Return what the archive keeps of one message of a trajectory."""
  record = builders.result_record(ST_TASK, trajectory=[message])
  dropped = {}
  (kept,) = fmt.trajectory_record(record, ST_TASK, "ST", dropped)["trajectory"]
  assert dropped == {}
  return kept


def test_reasoning_details_give_reasoning_text():
  # A model call through OpenRouter: the reasoning is in `reasoning_details`,
  # and `summary` repeats it.
  reasoning = "Find the playlist first.\n\nThen play it."
  kept = kept_message({
      "type": "ai",
      "data": {
          "content": "Searching for the playlist.",
          "summary": [{"text": reasoning, "type": "summary_text"}],
          "reasoning_details": [{
              "type": "reasoning.text",
              "text": reasoning,
              "format": "unknown",
              "index": 0,
          }],
          "served_by": "provider-7",
      },
  })

  assert kept == {
      "type": "ai",
      "data": {
          "content": "Searching for the playlist.",
          "reasoning_text": reasoning,
      },
  }


def test_several_reasoning_details_are_joined_with_a_blank_line():
  kept = kept_message({
      "type": "ai",
      "data": {
          "content": "",
          "reasoning_details": [
              {"type": "reasoning.text", "text": "  First the calendar. \n"},
              {"type": "reasoning.encrypted", "data": "b3BhcXVl"},
              {"type": "reasoning.summary", "summary": "Then the mail."},
              {"type": "reasoning.text", "text": ""},
              "not an object",
          ],
      },
  })

  assert kept["data"] == {
      "content": "",
      "reasoning_text": "First the calendar.\n\nThen the mail.",
  }


def test_a_summary_gives_reasoning_text_when_there_are_no_reasoning_details():
  kept = kept_message({
      "type": "ai",
      "data": {
          "content": "Done.",
          "summary": [
              {"text": "The event exists.", "type": "summary_text"},
              {"text": "Nothing to change.", "type": "summary_text"},
          ],
      },
  })

  assert kept["data"] == {
      "content": "Done.",
      "reasoning_text": "The event exists.\n\nNothing to change.",
  }


def test_reasoning_items_of_responses_output_give_reasoning_text():
  kept = kept_message({
      "type": "ai",
      "data": {
          "content": "Looking.",
          "responses_output": [
              {
                  "type": "reasoning",
                  "id": "rs_1",
                  "summary": [
                      {"text": "Check the calendar.", "type": "summary_text"},
                      {"text": "Then answer.", "type": "summary_text"},
                  ],
                  "encrypted_content": "b3BhcXVl",
              },
              {
                  "type": "message",
                  "id": "msg_1",
                  "content": [{"type": "output_text", "text": "Looking."}],
              },
              {"type": "function_call", "name": "calendar_list"},
          ],
      },
  })

  assert kept["data"] == {
      "content": "Looking.",
      "reasoning_text": "Check the calendar.\n\nThen answer.",
  }


def test_reasoning_that_two_provider_fields_repeat_is_kept_once():
  # What `OpenAIClient` stores for one call of the Responses API: `summary`
  # is built from the reasoning items that `responses_output` also holds.
  summary = [{"text": "Check the calendar first.", "type": "summary_text"}]
  kept = kept_message({
      "type": "ai",
      "data": {
          "content": "Looking.",
          "summary": summary,
          "responses_output": [
              {"type": "reasoning", "id": "rs_1", "summary": summary},
              {"type": "message", "id": "msg_1", "content": []},
          ],
      },
  })

  assert kept["data"]["reasoning_text"] == "Check the calendar first."


@pytest.mark.parametrize(
    "data",
    [
        {"content": "Done."},
        {"content": "Done.", "summary": None, "reasoning_details": None},
        {"content": "Done.", "summary": [], "responses_output": []},
        {
            "content": "Done.",
            "reasoning_details": [
                {"type": "reasoning.encrypted", "data": "b3BhcXVl"}
            ],
        },
        {"content": "Done.", "summary": [{"text": "  \n"}]},
        {
            "content": "Done.",
            "summary": "text, not a list",
            "responses_output": {"type": "reasoning"},
        },
        {
            "content": "Done.",
            "summary": ["text"],
            "responses_output": [
                {"type": "reasoning", "summary": ["text"]},
                "text",
            ],
        },
        {
            "content": "Done.",
            "reasoning_details": [
                {"type": "reasoning.summary", "summary": [{"text": "A list."}]}
            ],
        },
        {
            "content": "Done.",
            "responses_output": [
                {"type": "message", "summary": [{"text": "Not reasoning."}]}
            ],
        },
    ],
)
def test_a_message_without_reasoning_has_no_reasoning_text(data):
  kept = kept_message({"type": "ai", "data": data})

  assert kept == {"type": "ai", "data": {"content": "Done."}}


def test_thinking_blocks_stay_in_the_content_and_give_no_reasoning_text():
  content = [
      {"type": "thinking", "thinking": "The note goes to Ana."},
      {"type": "text", "text": "Sending it."},
  ]

  kept = kept_message({"type": "ai", "data": {"content": content}})

  assert kept == {"type": "ai", "data": {"content": content}}


def test_reasoning_outside_the_content_is_added_next_to_thinking_blocks():
  content = [{"type": "thinking", "thinking": "In the content."}]
  kept = kept_message({
      "type": "ai",
      "data": {
          "content": content,
          "reasoning_details": [{"type": "reasoning.text", "text": "Outside."}],
      },
  })

  assert kept["data"] == {"content": content, "reasoning_text": "Outside."}


@pytest.mark.parametrize("kind", ["system", "human", "tool"])
def test_only_a_model_message_gets_reasoning_text(kind):
  kept = kept_message({
      "type": kind,
      "data": {
          "content": "Text.",
          "reasoning_details": [{"type": "reasoning.text", "text": "Outside."}],
          "summary": [{"text": "Outside."}],
      },
  })

  assert kept == {"type": kind, "data": {"content": "Text."}}


# ---------------------------------------------------------------------------
# The trajectory archive.
# ---------------------------------------------------------------------------

MEMBERS = {"bbbbbbbb": b'{"b":1}', "aaaaaaaa": b'{"a":1}', "cccccccc": b"{}"}


def test_read_archive_returns_what_write_archive_wrote(tmp_path):
  path = tmp_path / "archive.tar.gz"

  fmt.write_archive(str(path), "entry", MEMBERS)

  with open(path, "rb") as handle:
    assert list(fmt.read_archive(handle, "entry")) == sorted(MEMBERS.items())
  with tarfile.open(path) as archive:
    assert archive.getnames() == [
        "entry/aaaaaaaa.json",
        "entry/bbbbbbbb.json",
        "entry/cccccccc.json",
    ]


def test_write_archive_gives_the_same_bytes_on_two_calls(tmp_path, monkeypatch):
  first, second = tmp_path / "first.tar.gz", tmp_path / "second-name.tar.gz"

  fmt.write_archive(str(first), "entry", MEMBERS)
  # Neither the time, nor the name of the file, nor the order in which the
  # members were collected is part of the archive.
  now = time.time()
  monkeypatch.setattr(time, "time", lambda: now + 86400 * 400)
  fmt.write_archive(str(second), "entry", dict(sorted(MEMBERS.items())))

  assert first.read_bytes() == second.read_bytes()


def test_write_archive_of_other_content_gives_other_bytes(tmp_path):
  first, second = tmp_path / "first.tar.gz", tmp_path / "second.tar.gz"

  fmt.write_archive(str(first), "entry", MEMBERS)
  fmt.write_archive(str(second), "entry", {**MEMBERS, "aaaaaaaa": b'{"a":2}'})

  assert first.read_bytes() != second.read_bytes()


def test_read_archive_reads_a_stream_that_cannot_seek():
  class Stream:

    def __init__(self, data):
      self._data = io.BytesIO(data)

    def read(self, size=-1):
      return self._data.read(size)

  data = builders.tar_gz([("entry/aaaaaaaa.json", b"{}")])

  assert list(fmt.read_archive(Stream(data), "entry")) == [("aaaaaaaa", b"{}")]


@pytest.mark.parametrize(
    "name",
    [
        "other/aaaaaaaa.json",
        "entry-2/aaaaaaaa.json",
        "../aaaaaaaa.json",
        "../entry/aaaaaaaa.json",
        "/entry/aaaaaaaa.json",
        "./entry/aaaaaaaa.json",
        "aaaaaaaa.json",
    ],
)
def test_read_archive_rejects_a_member_outside_the_entry_folder(name):
  data = builders.tar_gz([("entry/bbbbbbbb.json", b"{}"), (name, b"{}")])

  with pytest.raises(fmt.SubmissionError, match="unexpected archive member"):
    read(data)


@pytest.mark.parametrize(
    "name", ["entry/sub/aaaaaaaa.json", "entry/../entry/aaaaaaaa.json"]
)
def test_read_archive_rejects_a_nested_path(name):
  data = builders.tar_gz([(name, b"{}")])

  with pytest.raises(fmt.SubmissionError, match="unexpected archive member"):
    read(data)


def test_read_archive_rejects_a_member_that_is_not_a_json_file():
  data = builders.tar_gz([("entry/aaaaaaaa.txt", b"{}")])

  with pytest.raises(fmt.SubmissionError, match="unexpected archive member"):
    read(data)


@pytest.mark.parametrize(
    "kind",
    [
        tarfile.SYMTYPE,
        tarfile.LNKTYPE,
        tarfile.DIRTYPE,
        tarfile.FIFOTYPE,
        tarfile.CHRTYPE,
    ],
)
def test_read_archive_rejects_a_member_that_is_not_a_file(kind):
  member = tarfile.TarInfo("entry/aaaaaaaa.json")
  member.type = kind
  member.linkname = "entry/bbbbbbbb.json"
  data = builders.tar_gz([("entry/bbbbbbbb.json", b"{}"), member])

  with pytest.raises(fmt.SubmissionError, match="unexpected archive member"):
    read(data)


def test_read_archive_rejects_an_oversized_member(monkeypatch):
  monkeypatch.setattr(fmt, "MAX_MEMBER_BYTES", 10)
  at_the_limit = builders.tar_gz([("entry/aaaaaaaa.json", b"x" * 10)])
  over_the_limit = builders.tar_gz([("entry/aaaaaaaa.json", b"x" * 11)])

  assert read(at_the_limit) == [("aaaaaaaa", b"x" * 10)]
  with pytest.raises(fmt.SubmissionError, match="is too large"):
    read(over_the_limit)


def test_read_archive_rejects_an_archive_that_unpacks_to_too_much(monkeypatch):
  monkeypatch.setattr(fmt, "MAX_UNPACKED_BYTES", 20)
  two = [("entry/aaaaaaaa.json", b"x" * 10), ("entry/bbbbbbbb.json", b"x" * 10)]
  three = [*two, ("entry/cccccccc.json", b"x")]

  assert len(read(builders.tar_gz(two))) == 2
  with pytest.raises(fmt.SubmissionError, match="too many bytes"):
    read(builders.tar_gz(three))


@pytest.mark.parametrize("data", [b"", b"not an archive", b"<html></html>"])
def test_read_archive_reports_a_file_that_is_not_an_archive(data):
  with pytest.raises(fmt.SubmissionError, match="cannot be read"):
    read(data)


@pytest.mark.parametrize("kept", [5, 600, 30_000])
def test_read_archive_reports_an_archive_that_was_cut_short(kept):
  # Bytes that do not compress, so the cut falls inside the member.
  content = random.Random(0).randbytes(50_000)
  whole = builders.tar_gz([("entry/aaaaaaaa.json", content)])
  assert len(whole) > 50_000

  with pytest.raises(fmt.SubmissionError, match="cannot be read"):
    read(whole[:kept])


# ---------------------------------------------------------------------------
# The score file.
# ---------------------------------------------------------------------------


def test_a_valid_score_file_has_no_errors(valid):
  document, _ = valid

  assert submission_errors(document) == []
  assert set(document["tasks"]) == set(REFERENCE["tasks"])
  assert document["summary"] == {
      "Average": {"passed": 400, "scored": 400},
      "ST": {"passed": 100, "scored": 100},
      "IF": {"passed": 100, "scored": 100},
      "MT": {"passed": 100, "scored": 100},
      "MTIF": {"passed": 100, "scored": 100},
  }


def test_a_score_file_survives_json(valid):
  document, _ = valid

  assert submission_errors(json.loads(json.dumps(document))) == []


def test_a_score_file_with_failed_tasks_is_valid():
  records = []
  for number, task_id in enumerate(sorted(REFERENCE["tasks"])):
    record = builders.result_record(task_id)
    if number % 4 == 0:
      builders.set_verdict(record, "dblevel", False)
    if number % 4 == 1:
      record["final_assertion_verdict"] = False
    records.append(record)

  document, _ = builders.submission(records)

  assert submission_errors(document) == []
  assert document["summary"]["Average"] == {"passed": 200, "scored": 400}


@pytest.mark.parametrize("document", [None, [], "text", 1])
def test_a_score_file_that_is_not_an_object(document):
  assert only(submission_errors(document)) == "the score file must be an object"


def test_wrong_format(valid):
  document, _ = valid
  document["format"] = "another-format"

  assert only(submission_errors(document)) == (
      "format must be 'multiverse-leaderboard-submission'"
  )


def test_wrong_schema_version_ends_the_check(valid):
  document, _ = valid
  document["schema_version"] = 2
  document["release"] = "v9.9.9"  # Not read: the fields may mean other things.

  assert only(submission_errors(document)) == (
      "schema_version is 2; this check reads version 1"
  )


def test_unknown_top_level_field(valid):
  document, _ = valid
  document["notes"] = "Our best run."
  document["extra"] = 1

  assert only(submission_errors(document)) == (
      "the score file has unknown fields: extra, notes"
  )


def test_missing_top_level_field(valid):
  document, _ = valid
  del document["summary"]
  del document["trajectories"]

  assert only(submission_errors(document)) == (
      "the score file lacks summary, trajectories"
  )


@pytest.mark.parametrize(
    "field, value", [("release", "v1.0.0"), ("split", "test")]
)
def test_wrong_release_or_split(valid, field, value):
  document, _ = valid
  document[field] = value

  assert only(submission_errors(document)) == (
      f"{field} is {value!r}; this leaderboard is for {REFERENCE[field]!r}"
  )


@pytest.mark.parametrize(
    "entry_id", ["trial_model-hermes", "other_model-bare", "trial_model", None]
)
def test_bad_entry_id(valid, entry_id):
  document, _ = valid
  document["entry"]["id"] = entry_id

  assert only(submission_errors(document)) == (
      "entry.id must be '<entry.model.id>-<entry.harness>', or"
      " '<entry.model.id>_w_<entry.method.id>-<entry.harness>' with a method"
  )


@pytest.mark.parametrize(
    "model_id",
    [
        "Trial_Model",
        "trial-model",
        "trial model",
        "trial__model",
        "_trial",
        "trial_",
        "trial.model",
        "trial_modèle",
        "",
        "a" * 65,
    ],
)
def test_bad_model_id(valid, model_id):
  document, _ = valid
  document["entry"]["model"]["id"] = model_id
  document["entry"]["id"] = f"{model_id}-bare"

  assert only(submission_errors(document)) == (
      "entry.model.id must be lowercase letters, digits and underscores"
  )


def test_a_model_id_that_is_not_text(valid):
  document, _ = valid
  document["entry"]["model"]["id"] = 7
  document["entry"]["id"] = "7-bare"

  assert only(submission_errors(document)) == (
      "entry.model.id must be lowercase letters, digits and underscores"
  )


BAD_TEXT = [
    "<b>Trial</b>",
    "Trial <script>alert(1)</script>",
    "a > b",
    "",
    " Trial",
    "Trial ",
    "Trial\nModel",
    "Trial\x00",
    "x" * 81,
    None,
    7,
    ["Trial"],
]


@pytest.mark.parametrize("text", BAD_TEXT)
@pytest.mark.parametrize(
    "where, limit",
    [
        (("entry", "model", "name"), 60),
        (("entry", "model", "developer"), 60),
        (("entry", "submitter", "name"), 80),
    ],
)
def test_text_that_cannot_be_shown_as_it_is(valid, where, limit, text):
  document, _ = valid
  section, part, field = where
  document[section][part][field] = text

  assert only(submission_errors(document)) == (
      f"{section}.{part}.{field} must be 1 to {limit} printable characters"
  )


def test_text_at_its_limit_and_in_other_scripts_is_accepted(valid):
  document, _ = valid
  document["entry"]["model"]["name"] = "模" * 60
  document["entry"]["model"]["developer"] = "Lab & Co. (Zürich)"
  document["entry"]["submitter"]["name"] = "s" * 80

  assert submission_errors(document) == []


BAD_URLS = [
    "http://example.org/model",
    "ftp://example.org/model",
    "javascript:alert(1)",
    "example.org/model",
    "https://",
    "https://example.org/a b",
    'https://example.org/"onmouseover="x',
    "https://example.org/<script>",
    "https://example.org/'x",
    "https://example.org/\\x",
    " https://example.org",
    "https://example.org/" + "a" * 500,
    7,
    None,
]


@pytest.mark.parametrize("url", BAD_URLS)
@pytest.mark.parametrize("part", ["model", "submitter"])
def test_an_address_that_is_not_https(valid, part, url):
  document, _ = valid
  document["entry"][part]["url"] = url

  assert (
      only(submission_errors(document))
      == {
          "model": (
              "entry.model.url must be the https address of a page about the"
              " model"
          ),
          "submitter": "entry.submitter.url must be an https address",
      }[part]
  )


def test_an_entry_needs_the_page_of_its_model(valid):
  # The model name on the leaderboard links to it.
  document, _ = valid
  del document["entry"]["model"]["url"]

  assert only(submission_errors(document)) == "entry.model lacks url"


def test_the_address_of_the_submitter_is_optional(valid):
  document, _ = valid
  del document["entry"]["submitter"]["url"]

  assert submission_errors(document) == []


def test_unknown_field_in_the_entry(valid):
  document, _ = valid
  document["entry"]["model"]["license"] = "MIT"
  document["entry"]["submitter"]["email"] = "lab@example.org"

  assert submission_errors(document) == [
      "entry.model has unknown fields: license",
      "entry.submitter has unknown fields: email",
  ]


def test_missing_field_of_the_entry(valid):
  document, _ = valid
  del document["entry"]["submitter"]
  del document["entry"]["harness"]

  assert only(submission_errors(document)) == "entry lacks harness, submitter"


@pytest.mark.parametrize(
    "section, name",
    [
        ("entry", "entry"),
        ("run", "run"),
        ("trajectories", "trajectories"),
    ],
)
@pytest.mark.parametrize("value", [None, [], "text"])
def test_a_section_that_is_not_an_object(valid, section, name, value):
  document, _ = valid
  document[section] = value

  assert only(submission_errors(document)) == f"{name} must be an object"


def test_an_entry_with_a_method(valid):
  document, _ = valid
  entry = document["entry"]
  entry["method"] = {"id": "my_loop", "name": "My Loop"}
  entry["id"] = fmt.entry_id_of(entry["model"]["id"], "bare", "my_loop")
  assert submission_errors(document) == []
  assert entry["id"] == f"{entry['model']['id']}_w_my_loop-bare"

  # The id of the entry names the method.
  entry["id"] = fmt.entry_id_of(entry["model"]["id"], "bare")
  assert only(submission_errors(document)).startswith("entry.id must be")


@pytest.mark.parametrize(
    "method, error",
    [
        (None, "entry.method must be an object"),
        ("My Loop", "entry.method must be an object"),
        ({"name": "My Loop"}, "entry.method lacks id"),
        ({"id": "My Loop", "name": "My Loop"}, "entry.method.id must be"),
        ({"id": "loop", "name": ""}, "entry.method.name must be"),
        (
            {"id": "loop", "name": "Loop", "url": "http://x"},
            "entry.method.url must be",
        ),
    ],
)
def test_a_bad_method(valid, method, error):
  document, _ = valid
  entry = document["entry"]
  entry["method"] = method
  if isinstance(method, dict) and fmt.is_model_id(method.get("id")):
    entry["id"] = fmt.entry_id_of(entry["model"]["id"], "bare", method["id"])

  errors = submission_errors(document)

  assert errors and errors[0].startswith(error), errors


def test_parts_of_the_entry_and_the_run_that_are_not_objects(valid):
  document, _ = valid
  document["entry"]["model"] = "Trial Model"
  document["entry"]["submitter"] = ["Trial Lab"]

  assert submission_errors(document) == [
      "entry.model must be an object",
      "entry.submitter must be an object",
  ]


def test_unknown_and_missing_fields_of_the_archive_description(valid):
  document, _ = valid
  del document["trajectories"]["bytes"]
  document["trajectories"]["mirror"] = "https://example.org/mirror.tar.gz"

  assert submission_errors(document) == [
      "trajectories lacks bytes",
      "trajectories has unknown fields: mirror",
  ]


def test_bad_model_access(valid):
  document, _ = valid
  document["entry"]["model"]["access"] = "partly open"

  assert only(submission_errors(document)) == (
      "entry.model.access must be 'open' or 'closed'"
  )


def test_unknown_harness(valid):
  document, _ = valid
  document["entry"]["harness"] = "my-harness"
  document["entry"]["id"] = "trial_model-my-harness"

  assert only(submission_errors(document)).startswith(
      "entry.harness must be one of bare, hermes,"
  )


@pytest.mark.parametrize(
    "date",
    [
        "28/11/2026",
        "2026-13-01",
        "2026-02-30",
        "2026-11-28T12:00:00Z",
        20261128,
    ],
)
def test_bad_submission_date(valid, date):
  document, _ = valid
  document["entry"]["submitted_on"] = date

  assert only(submission_errors(document)) == (
      "entry.submitted_on must be a date as YYYY-MM-DD"
  )


@pytest.mark.parametrize(
    "field, value",
    [
        ("verifier_model", "gemini_3_flash"),
        ("max_model_calls_allowed", 1000),
        ("max_model_calls_allowed", None),
        ("user_simulator_model", "gemini_3_flash"),
        ("api_version", "v1.0.0"),
    ],
)
def test_a_run_setting_the_leaderboard_does_not_accept(valid, field, value):
  document, _ = valid
  document["run"][field] = value

  assert only(submission_errors(document)) == (
      f"run.{field} is {value!r}; the leaderboard requires {REFERENCE[field]!r}"
  )


@pytest.mark.parametrize(
    "field, value",
    [
        ("max_model_calls_allowed", "320"),
        ("max_model_calls_allowed", 320.0),
    ],
)
def test_a_run_setting_of_another_type_is_not_the_required_one(
    valid, field, value
):
  document, _ = valid
  document["run"][field] = value

  assert only(submission_errors(document)).startswith(f"run.{field} is ")


@pytest.mark.parametrize("votes", [0, -1, 2, 5, True, 1.0, 3.0, "1", "3", None])
def test_run_must_declare_an_accepted_integer_vote_count(valid, votes):
  document, _ = valid
  document["run"]["number_of_verifier_votes"] = votes

  assert only(submission_errors(document)) == (
      f"run.number_of_verifier_votes is {votes!r}; the leaderboard accepts 1"
      " or 3"
  )


def test_the_reference_requires_the_settings_of_the_paper():
  assert REFERENCE["release"] == "v1.1.0"
  assert REFERENCE["split"] == "validation"
  assert REFERENCE["number_of_verifier_votes"] == 3
  assert REFERENCE["allowed_verifier_votes"] == [1, 3]
  assert REFERENCE["max_model_calls_allowed"] == 320
  assert REFERENCE["verifier_model"] == "gemini_3_1_pro_high"


def test_a_score_file_records_no_code_commits(valid):
  document, _ = valid
  document["run"]["code"] = {"commits": [builders.COMMIT], "dirty": False}

  assert only(submission_errors(document)) == "run has unknown fields: code"


def test_wrong_dataset_hash(valid):
  document, _ = valid
  document["run"]["datasets"]["MT"] = "0" * 64

  assert only(submission_errors(document)).startswith(
      "run.datasets.MT is not the released MT file of v1.1.0"
  )


def test_dataset_hashes_of_two_settings_exchanged(valid):
  document, _ = valid
  datasets = document["run"]["datasets"]
  datasets["ST"], datasets["IF"] = datasets["IF"], datasets["ST"]

  errors = submission_errors(document)

  assert len(errors) == 2
  assert errors[0].startswith("run.datasets.ST is not the released ST file")
  assert errors[1].startswith("run.datasets.IF is not the released IF file")


@pytest.mark.parametrize("change", ["missing", "extra"])
def test_datasets_must_be_the_four_settings(valid, change):
  document, _ = valid
  if change == "missing":
    del document["run"]["datasets"]["MTIF"]
  else:
    document["run"]["datasets"]["TEST"] = "0" * 64

  assert only(submission_errors(document)) == (
      "run.datasets must have exactly ST, IF, MT, MTIF"
  )


@pytest.mark.parametrize(
    "harness, agent",
    [
        ("bare", "bare_harness_agent"),
        ("openhands", "end_user_harness_agent"),
    ],
)
def test_the_agent_of_the_harness_is_accepted(valid, harness, agent):
  document, _ = valid
  document["entry"]["harness"] = harness
  document["entry"]["id"] = f"trial_model-{harness}"
  document["run"]["agent"] = agent

  assert submission_errors(document) == []


@pytest.mark.parametrize("agent", ["", None, 7, "llm_agent", "another_agent"])
def test_the_agent_of_a_run_must_be_one_of_the_two_agents(valid, agent):
  document, _ = valid
  document["run"]["agent"] = agent

  assert only(submission_errors(document)) == (
      "run.agent must be one of: bare_harness_agent, end_user_harness_agent"
  )


@pytest.mark.parametrize(
    "harness, agent",
    [
        ("bare", "end_user_harness_agent"),
        ("hermes", "bare_harness_agent"),
    ],
)
def test_the_agent_must_be_the_one_of_the_harness(valid, harness, agent):
  document, _ = valid
  document["entry"]["harness"] = harness
  document["entry"]["id"] = f"trial_model-{harness}"
  document["run"]["agent"] = agent

  expected = (
      "bare_harness_agent" if harness == "bare" else "end_user_harness_agent"
  )
  assert only(submission_errors(document)) == (
      f"run.agent must be {expected!r} under the {harness} harness"
  )


@pytest.mark.parametrize(
    "moment",
    [
        "2026-11-28 12:30:00",
        "2026-11-28T12:30:00",
        "2026-11-28T12:30:00+01:00",
        "2026-11-28",
        "",
        None,
    ],
)
def test_completion_time_that_is_not_utc(valid, moment):
  document, _ = valid
  document["run"]["completed_at"] = moment

  assert only(submission_errors(document)) == (
      "run.completed_at must be a UTC time ending in Z"
  )


def test_completion_time_without_a_fraction_is_accepted(valid):
  document, _ = valid
  document["run"]["completed_at"] = "2026-11-28T12:30:00Z"

  assert submission_errors(document) == []


def test_resolved_model_name_is_optional_but_must_be_text(valid):
  document, _ = valid
  del document["run"]["resolved_model_name"]
  assert submission_errors(document) == []

  document["run"]["resolved_model_name"] = None
  assert only(submission_errors(document)) == (
      "run.resolved_model_name must be printable text"
  )


@pytest.mark.parametrize("name", [None, "", "<model>", 7])
def test_bad_action_model(valid, name):
  document, _ = valid
  document["run"]["action_model"] = name

  assert only(submission_errors(document)) == (
      "run.action_model must name the model of the run"
  )


@pytest.mark.parametrize("field", fmt.TOKEN_USAGE_FIELDS)
def test_token_usage_is_optional_and_maps_names_to_counts(valid, field):
  document, _ = valid
  document["run"][field] = {
      "input_tokens": 1200,
      "output_tokens": 300,
      "reasoning_tokens": None,
      "total_tokens": 1500,
  }

  assert submission_errors(document) == []


@pytest.mark.parametrize(
    "usage",
    [
        {"input_tokens": -1},
        {"input_tokens": 1.5},
        {"input_tokens": "many"},
        {"input_tokens": True},
        {"t" * 41: 1},
        {f"field_{number}": 1 for number in range(13)},
        [1200, 300],
        "1500",
    ],
)
@pytest.mark.parametrize("field", fmt.TOKEN_USAGE_FIELDS)
def test_bad_token_usage(valid, usage, field):
  document, _ = valid
  document["run"][field] = usage

  assert only(submission_errors(document)) == (
      f"run.{field} must map names to token counts"
  )


def test_unknown_and_missing_fields_of_the_run(valid):
  document, _ = valid
  document["run"]["temperature"] = 0.2
  del document["run"]["agent"]

  errors = submission_errors(document)

  assert errors == ["run lacks agent", "run has unknown fields: temperature"]


def test_missing_task(valid):
  document, _ = valid
  del document["tasks"][ST_TASK]
  del document["tasks"][IF_TASK]
  recount(document)

  assert only(submission_errors(document)) == (
      f"2 validation tasks have no result, for example {min(ST_TASK, IF_TASK)}"
  )


def test_extra_task(valid):
  document, _ = valid
  document["tasks"]["zzzzzzzz"] = copy.deepcopy(document["tasks"][ST_TASK])
  recount(document)

  assert only(submission_errors(document)) == (
      "1 results are not validation tasks of v1.1.0, for example 'zzzzzzzz'"
  )


def test_a_task_exchanged_for_another_is_both_missing_and_extra(valid):
  document, _ = valid
  document["tasks"]["zzzzzzzz"] = document["tasks"].pop(ST_TASK)

  errors = submission_errors(document)

  assert len(errors) == 2
  assert errors[0].startswith("1 validation tasks have no result")
  assert errors[1].startswith("1 results are not validation tasks")


@pytest.mark.parametrize("task_id", ["Task-1", "short", "a" * 65, "abc def gh"])
def test_a_key_of_tasks_that_is_not_a_task_id(valid, task_id):
  document, _ = valid
  document["tasks"][task_id] = copy.deepcopy(document["tasks"][ST_TASK])
  recount(document)

  errors = submission_errors(document)

  assert len(errors) == 2
  assert errors[0].startswith("1 results are not validation tasks")
  assert errors[1] == f"tasks.{task_id}: not a task id"


def test_wrong_setting_for_a_task(valid):
  document, _ = valid
  document["tasks"][ST_TASK]["setting"] = "MT"
  recount(document)

  assert only(submission_errors(document)) == (
      f"tasks.{ST_TASK}.setting is MT; the task is ST"
  )


def test_a_setting_that_does_not_exist(valid):
  document, _ = valid
  document["tasks"][ST_TASK]["setting"] = "XL"
  recount(document)

  assert submission_errors(document) == [
      f"tasks.{ST_TASK}.setting is not a task setting",
      f"tasks.{ST_TASK}.setting is XL; the task is ST",
  ]


@pytest.mark.parametrize("setting", [["ST"], {"name": "ST"}, None, 7])
def test_a_setting_that_is_not_text_is_reported_not_raised(valid, setting):
  document, _ = valid
  document["tasks"][ST_TASK]["setting"] = setting

  errors = submission_errors(document)

  assert f"tasks.{ST_TASK}.setting is not a task setting" in errors
  assert "summary does not equal the counts of the task results" in errors


def test_a_check_marked_not_applicable_that_applies_to_the_task(valid):
  document, _ = valid
  # Without the verdict of `final_response` the task would still count as passed.
  document["tasks"][ST_FINAL_RESPONSE_TASK]["checks"][
      "final_response"
  ] = NOT_APPLICABLE

  assert only(submission_errors(document)) == (
      f"tasks.{ST_FINAL_RESPONSE_TASK}: the checks with a verdict are"
      " final_assertion, dblevel; this task has final_assertion, dblevel,"
      " final_response"
  )


def test_a_verdict_of_a_check_that_does_not_apply_to_the_task(valid):
  document, _ = valid
  document["tasks"][ST_TASK]["checks"]["instruction"] = PASS

  assert only(submission_errors(document)) == (
      f"tasks.{ST_TASK}: the checks with a verdict are final_assertion,"
      " dblevel, instruction; this task has final_assertion, dblevel"
  )


@pytest.mark.parametrize("check", ["final_assertion", "dblevel"])
def test_a_required_check_without_a_verdict(valid, check):
  document, _ = valid
  task = document["tasks"][ST_TASK]
  task["checks"][check] = NOT_APPLICABLE
  task["passed"] = False
  recount(document)

  errors = submission_errors(document)

  assert errors[0] == f"tasks.{ST_TASK}: a required check has no verdict"
  assert len(errors) == 2  # And the checks are not those of the task.


@pytest.mark.parametrize(
    "checks",
    [
        {"final_assertion": PASS, "dblevel": PASS},
        {
            "final_assertion": PASS,
            "dblevel": "passed",
            "final_response": NOT_APPLICABLE,
            "instruction": NOT_APPLICABLE,
        },
        {
            "final_assertion": True,
            "dblevel": True,
            "final_response": None,
            "instruction": None,
        },
        {
            "final_assertion": PASS,
            "dblevel": PASS,
            "final_response": NOT_APPLICABLE,
            "instruction": NOT_APPLICABLE,
            "style": PASS,
        },
        [PASS, PASS, NOT_APPLICABLE, NOT_APPLICABLE],
        None,
    ],
)
def test_checks_that_are_not_the_four_verdicts(valid, checks):
  document, _ = valid
  document["tasks"][ST_TASK]["checks"] = checks

  assert only(submission_errors(document)) == (
      f"tasks.{ST_TASK}.checks must give final_assertion, dblevel,"
      " final_response, instruction as pass, fail or not_applicable"
  )


def test_passed_that_does_not_follow_from_the_checks(valid):
  document, _ = valid
  document["tasks"][ST_TASK]["passed"] = False
  document["tasks"][IF_TASK]["checks"]["instruction"] = FAIL  # Still `passed`.
  recount(document)

  assert submission_errors(document) == [
      f"tasks.{task_id}.passed does not follow from its checks"
      for task_id in sorted([ST_TASK, IF_TASK])
  ]


@pytest.mark.parametrize("passed", [1, "true", None])
def test_passed_that_is_not_a_truth_value(valid, passed):
  document, _ = valid
  document["tasks"][ST_TASK]["passed"] = passed
  recount(document)

  assert only(submission_errors(document)) == (
      f"tasks.{ST_TASK}.passed does not follow from its checks"
  )


def test_a_failed_task_reported_as_failed_is_accepted(valid):
  document, _ = valid
  document["tasks"][IF_TASK]["checks"]["instruction"] = FAIL
  document["tasks"][IF_TASK]["passed"] = False
  recount(document)

  assert submission_errors(document) == []
  assert document["summary"]["IF"] == {"passed": 99, "scored": 100}


@pytest.mark.parametrize(
    "summary_change",
    [
        lambda summary: summary["ST"].update(passed=99),
        lambda summary: summary["Average"].update(passed=401),
        lambda summary: summary["MT"].update(scored=101),
        lambda summary: summary.pop("MTIF"),
        lambda summary: summary.update(TEST={"passed": 0, "scored": 0}),
    ],
)
def test_wrong_summary(valid, summary_change):
  document, _ = valid
  summary_change(document["summary"])

  assert only(submission_errors(document)) == (
      "summary does not equal the counts of the task results"
  )


def test_a_summary_that_claims_more_than_the_tasks_show(valid):
  document, _ = valid
  document["tasks"][ST_TASK]["checks"]["dblevel"] = FAIL
  document["tasks"][ST_TASK]["passed"] = False

  assert only(submission_errors(document)) == (
      "summary does not equal the counts of the task results"
  )


@pytest.mark.parametrize(
    "field, value, problem",
    [
        ("termination", "Completed!", "is not a termination reason"),
        ("termination", "", "is not a termination reason"),
        ("termination", None, "is not a termination reason"),
        ("model_calls", -1, "must be a count or null"),
        ("tool_calls", 1.5, "must be a count or null"),
        ("turns", "1", "must be a count or null"),
        ("turns", True, "must be a count or null"),
        ("trajectory_sha256", "0" * 63, "must be a sha256"),
        ("trajectory_sha256", "G" * 64, "must be a sha256"),
        ("trajectory_sha256", None, "must be a sha256"),
    ],
)
def test_bad_field_of_a_task(valid, field, value, problem):
  document, _ = valid
  document["tasks"][ST_TASK][field] = value

  assert only(submission_errors(document)) == (
      f"tasks.{ST_TASK}.{field} {problem}"
  )


def test_counts_of_a_task_may_be_unknown(valid):
  document, _ = valid
  for field in ("model_calls", "tool_calls", "turns"):
    document["tasks"][ST_TASK][field] = None

  assert submission_errors(document) == []


def test_unknown_and_missing_fields_of_a_task(valid):
  document, _ = valid
  document["tasks"][ST_TASK]["score"] = 1.0
  del document["tasks"][ST_TASK]["turns"]

  assert submission_errors(document) == [
      f"tasks.{ST_TASK} lacks turns",
      f"tasks.{ST_TASK} has unknown fields: score",
  ]


def test_many_problems_in_tasks_are_counted_not_all_listed(valid):
  document, _ = valid
  for task in document["tasks"].values():
    task["termination"] = "Not a reason"

  errors = submission_errors(document)

  assert len(errors) == 41
  assert errors[-1] == "... 400 problems in tasks in total"
  assert all(
      "termination is not a termination reason" in e for e in errors[:40]
  )


def test_tasks_that_are_not_an_object(valid):
  document, _ = valid
  document["tasks"] = list(document["tasks"].values())

  assert only(submission_errors(document)) == (
      "tasks must be an object keyed by task id"
  )


def test_the_archive_is_named_by_hash_and_size_and_has_no_address(valid):
  document, _ = valid
  assert set(document["trajectories"]) == {"sha256", "bytes"}

  document["trajectories"]["url"] = "https://example.org/trajectories.tar.gz"

  assert only(submission_errors(document)) == (
      "trajectories has unknown fields: url"
  )


def test_the_two_files_of_an_entry_lie_side_by_side_in_the_leaderboard():
  assert fmt.score_file_path("v1.1.0", "trial_model-bare") == (
      "submissions/v1.1.0/trial_model-bare.json"
  )
  assert fmt.archive_path("v1.1.0", "trial_model-bare") == (
      "submissions/v1.1.0/trial_model-bare.trajectories.tar.gz"
  )
  assert fmt.ARCHIVE_SUFFIX == ".trajectories.tar.gz"


def test_the_archive_fits_a_file_of_the_leaderboard_repository():
  # GitHub refuses a file of more than 100 MB.
  assert fmt.MAX_ARCHIVE_BYTES == 95 * 1024 * 1024


@pytest.mark.parametrize("digest", ["", "0" * 63, "0" * 65, "A" * 64, None, 7])
def test_bad_archive_hash(valid, digest):
  document, _ = valid
  document["trajectories"]["sha256"] = digest

  assert only(submission_errors(document)) == (
      "trajectories.sha256 must be a sha256"
  )


@pytest.mark.parametrize(
    "size", [0, -1, fmt.MAX_ARCHIVE_BYTES + 1, 1.5, "1024", None, True]
)
def test_bad_archive_size(valid, size):
  document, _ = valid
  document["trajectories"]["bytes"] = size

  assert only(submission_errors(document)) == (
      "trajectories.bytes must be the size of the archive, at most 95 MB"
  )


def test_archive_size_at_the_limit_is_accepted(valid):
  document, _ = valid
  document["trajectories"]["bytes"] = fmt.MAX_ARCHIVE_BYTES

  assert submission_errors(document) == []


def test_every_problem_is_reported_together(valid):
  document, _ = valid
  document["entry"]["model"]["name"] = "<Trial>"
  document["run"]["number_of_verifier_votes"] = 5
  document["run"]["completed_at"] = "yesterday"
  document["tasks"][ST_TASK]["passed"] = False
  document["trajectories"]["sha256"] = ""

  errors = submission_errors(document)

  assert len(errors) == 6
  assert errors[0].startswith("entry.model.name must be")
  assert errors[1].startswith("run.number_of_verifier_votes is 5")
  assert errors[2].startswith("run.completed_at must be a UTC time")
  assert errors[3].endswith("passed does not follow from its checks")
  assert errors[4].startswith("summary does not equal")
  assert errors[5] == "trajectories.sha256 must be a sha256"


def test_a_reference_without_tasks_checks_the_number_of_results(valid):
  document, _ = valid
  reference = {key: value for key, value in REFERENCE.items() if key != "tasks"}
  assert fmt.check_submission(document, reference) == []

  del document["tasks"][ST_TASK]
  recount(document)

  assert only(fmt.check_submission(document, reference)) == (
      "ST has 99 results; the release has 100 tasks"
  )


def test_summary_of_counts_passed_and_scored_tasks_per_setting():
  tasks = {
      "a": {"setting": "ST", "passed": True},
      "b": {"setting": "ST", "passed": False},
      "c": {"setting": "MTIF", "passed": True},
      "d": {"setting": "XL", "passed": True},
  }

  assert fmt.summary_of(tasks) == {
      "Average": {"passed": 3, "scored": 4},
      "ST": {"passed": 1, "scored": 2},
      "IF": {"passed": 0, "scored": 0},
      "MT": {"passed": 0, "scored": 0},
      "MTIF": {"passed": 1, "scored": 1},
  }


# ---------------------------------------------------------------------------
# The archive against its score file.
# ---------------------------------------------------------------------------


def test_a_valid_archive_has_no_errors(valid, tmp_path):
  document, members = valid
  seen = {}

  errors = archive_errors(
      document, members, tmp_path, on_member=seen.__setitem__
  )

  assert errors == []
  assert set(seen) == set(REFERENCE["tasks"])
  assert seen[ST_TASK] == json.loads(members[ST_TASK])
  assert submission_errors(document) == []


def test_a_member_whose_bytes_changed(valid, tmp_path):
  document, members = valid
  members[ST_TASK] = members[ST_TASK].replace(b"The note", b"The memo")

  assert only(archive_errors(document, members, tmp_path)) == (
      f"{ST_TASK}: the trajectory is not the one the score file names"
  )


def test_a_member_with_other_whitespace_is_not_the_named_file(valid, tmp_path):
  document, members = valid
  members[ST_TASK] = members[ST_TASK] + b"\n"

  assert only(archive_errors(document, members, tmp_path)) == (
      f"{ST_TASK}: the trajectory is not the one the score file names"
  )


def test_a_missing_member(valid, tmp_path):
  document, members = valid
  del members[ST_TASK]
  del members[IF_TASK]

  assert only(archive_errors(document, members, tmp_path)) == (
      f"the archive lacks 2 trajectories, for example {min(ST_TASK, IF_TASK)}"
  )


def test_a_member_whose_votes_give_another_verdict_than_the_score_file(
    valid, tmp_path
):
  document, members = valid
  # The archive says `dblevel` failed, by its verdict and its votes. The
  # score file names these bytes and still says the task passed.
  builders.replace_member(
      document,
      members,
      ST_TASK,
      lambda record: builders.set_verdict(record, "dblevel", False),
  )
  assert document["tasks"][ST_TASK]["passed"] is True
  assert submission_errors(document) == []

  assert only(archive_errors(document, members, tmp_path)) == (
      f"{ST_TASK}: the score file disagrees with the trajectory on checks,"
      " passed"
  )


def test_a_member_whose_verdict_is_not_the_majority_of_its_votes(
    valid, tmp_path
):
  document, members = valid
  # Two of three votes say `dblevel` failed, yet the verdict says it passed.
  builders.replace_member(
      document,
      members,
      ST_TASK,
      lambda record: builders.set_verdict(
          record, "dblevel", True, votes=[False, False, True]
      ),
  )

  assert only(archive_errors(document, members, tmp_path)) == (
      f"{ST_TASK}: the verdict of dblevel is not the majority of its votes"
  )


@pytest.mark.parametrize(
    ("key", "older_key"), [("voter_id", "pass"), ("output_text", "result")]
)
def test_archive_requires_the_current_voter_and_evidence_fields(
    valid, tmp_path, key, older_key
):
  document, members = valid

  def rename_ballot_field(record):
    vote = record["verifier_votes"][0]
    owner = vote if key == "voter_id" else vote["dblevel"]
    owner[older_key] = owner.pop(key)

  builders.replace_member(document, members, ST_TASK, rename_ballot_field)
  errors = archive_errors(document, members, tmp_path)
  assert any(ST_TASK in error for error in errors)


def test_a_member_that_fails_a_check_the_score_file_calls_not_applicable(
    valid, tmp_path
):
  document, members = valid
  builders.replace_member(
      document,
      members,
      ST_TASK,
      lambda record: builders.set_verdict(record, "instruction", False),
  )

  assert only(archive_errors(document, members, tmp_path)) == (
      f"{ST_TASK}: the score file disagrees with the trajectory on checks,"
      " passed"
  )


def test_a_member_with_an_unexpected_field(valid, tmp_path):
  document, members = valid

  def add_fields(record):
    record["initial_db_state"] = {"mail": {"sent": []}}
    record["notes"] = "added by hand"

  builders.replace_member(document, members, ST_TASK, add_fields)

  assert only(archive_errors(document, members, tmp_path)) == (
      f"{ST_TASK}: unexpected fields initial_db_state, notes"
  )


@pytest.mark.parametrize("votes", [[True], [True] * 5, [True, True]])
def test_a_member_with_the_wrong_number_of_votes(valid, tmp_path, votes):
  document, members = valid
  builders.replace_member(
      document,
      members,
      ST_TASK,
      lambda record: builders.set_verdict(record, "dblevel", True, votes=votes),
  )

  assert only(archive_errors(document, members, tmp_path)) == (
      f"{ST_TASK}: dblevel vote count is {len(votes)}; the run declares 3"
  )


@pytest.mark.parametrize(
    "no_verdict", [{}, {"verdict": None}, {"verdict": "pass"}]
)
def test_a_member_with_votes_that_carry_no_verdict(valid, tmp_path, no_verdict):
  document, members = valid

  # Three passes are recorded, but two of them reached no verdict: the one
  # verdict that is left is not a vote of three.
  def empty_two_votes(record):
    for vote in record["verifier_votes"][1:]:
      vote["dblevel"] = {"output_text": "No verdict.", **no_verdict}

  builders.replace_member(document, members, ST_TASK, empty_two_votes)

  assert only(archive_errors(document, members, tmp_path)) == (
      f"{ST_TASK}: dblevel vote count is 1; the run declares 3"
  )


def test_a_member_with_reasoning_text_agrees_with_its_score_file(tmp_path):
  record = builders.result_record(ST_TASK)
  record["trajectory"][2]["data"]["reasoning_details"] = [
      {"type": "reasoning.text", "text": "The note goes to Ana."}
  ]
  document, members = builders.submission([record])

  member = json.loads(members[ST_TASK])

  assert member["trajectory"][2]["data"]["reasoning_text"] == (
      "The note goes to Ana."
  )
  assert b"reasoning_details" not in members[ST_TASK]
  assert archive_errors(document, members, tmp_path) == []


def test_the_vote_count_is_not_checked_for_a_check_that_does_not_apply(
    valid, tmp_path
):
  document, members = valid
  record = json.loads(members[ST_TASK])

  assert fmt.verifier_vote_count(record, "final_response") == 0
  assert archive_errors(document, members, tmp_path) == []


@pytest.mark.parametrize(
    "field", ["api_version", "user_simulator_model", "verifier_model"]
)
def test_a_member_of_a_run_with_another_setting(valid, tmp_path, field):
  document, members = valid
  builders.replace_member(
      document, members, ST_TASK, lambda record: record.update({field: "other"})
  )

  assert only(archive_errors(document, members, tmp_path)) == (
      f"{ST_TASK}: {field} is 'other'; the leaderboard requires"
      f" {REFERENCE[field]!r}"
  )


@pytest.mark.parametrize("version", [None, 0, 2, "1"])
def test_a_member_of_another_result_format(valid, tmp_path, version):
  document, members = valid
  builders.replace_member(
      document,
      members,
      ST_TASK,
      lambda record: record.update(schema_version=version),
  )

  assert only(archive_errors(document, members, tmp_path)) == (
      f"{ST_TASK}: not a result file of version 1"
  )


@pytest.mark.parametrize(
    "change",
    [
        {"task_id": MT_TASK},
        {"sample_id": f"00001_{MT_TASK}"},
        {"sample_id": None},
    ],
)
def test_a_member_that_is_the_trajectory_of_another_task(
    valid, tmp_path, change
):
  document, members = valid
  builders.replace_member(
      document, members, ST_TASK, lambda record: record.update(change)
  )

  assert only(archive_errors(document, members, tmp_path)) == (
      f"{ST_TASK}: the trajectory belongs to another task"
  )


def test_the_trajectory_of_one_task_under_the_name_of_another(valid, tmp_path):
  document, members = valid
  # Another task of the same setting with the same checks, so only the
  # identity of the trajectory differs.
  other = next(
      task_id
      for task_id in builders.task_ids_of("ST")
      if task_id != ST_TASK
      and REFERENCE["tasks"][task_id] == REFERENCE["tasks"][ST_TASK]
  )
  members[ST_TASK] = members[other]
  document["tasks"][ST_TASK]["trajectory_sha256"] = document["tasks"][other][
      "trajectory_sha256"
  ]

  assert only(archive_errors(document, members, tmp_path)) == (
      f"{ST_TASK}: the trajectory belongs to another task"
  )


@pytest.mark.parametrize(
    "field, value, differing",
    [
        ("number_of_model_calls", 99, "model_calls"),
        ("number_of_tool_calls", 0, "tool_calls"),
        ("number_of_turns", 3, "turns"),
        ("termination_reason", "max_model_calls", "termination"),
        ("setting", "MT", "setting"),
        ("final_assertion_verdict", False, "checks, passed"),
    ],
)
def test_a_member_that_differs_from_its_entry_in_the_score_file(
    valid, tmp_path, field, value, differing
):
  document, members = valid
  builders.replace_member(
      document, members, ST_TASK, lambda record: record.update({field: value})
  )

  assert only(archive_errors(document, members, tmp_path)) == (
      f"{ST_TASK}: the score file disagrees with the trajectory on {differing}"
  )


@pytest.mark.parametrize("data", [b"not json", b"[]", b'"text"', b"null", b""])
def test_a_member_that_is_not_a_json_object(valid, tmp_path, data):
  document, members = valid
  members[ST_TASK] = data
  document["tasks"][ST_TASK]["trajectory_sha256"] = fmt.sha256_hex(data)

  assert only(archive_errors(document, members, tmp_path)) == (
      f"{ST_TASK}: the trajectory is not a JSON object"
  )


def test_a_member_that_is_not_a_task_of_the_score_file(valid, tmp_path):
  document, members = valid
  members["zzzzzzzz"] = members[ST_TASK]

  assert only(archive_errors(document, members, tmp_path)) == (
      "archive member 'zzzzzzzz' is not a task of the score file"
  )


def test_a_member_that_is_in_the_archive_twice():
  record = builders.result_record(ST_TASK)
  document, members = builders.submission([record])
  name = fmt.member_name(document["entry"]["id"], ST_TASK)
  data = builders.tar_gz([(name, members[ST_TASK]), (name, members[ST_TASK])])

  errors = fmt.check_archive(document, io.BytesIO(data), REFERENCE)

  assert only(errors) == (
      f"archive member {ST_TASK!r} is not a task of the score file"
  )


def test_an_archive_of_another_entry(valid, tmp_path):
  document, members = valid
  path = tmp_path / "other.tar.gz"
  fmt.write_archive(str(path), "other_model-bare", members)

  with open(path, "rb") as handle:
    errors = fmt.check_archive(document, handle, REFERENCE)

  assert only(errors) == (
      f"unexpected archive member 'other_model-bare/{min(members)}.json'"
  )


def test_an_archive_that_cannot_be_read(valid):
  document, _ = valid

  errors = fmt.check_archive(
      document, io.BytesIO(b"<html>Sign in</html>"), REFERENCE
  )

  assert only(errors) == "the trajectory archive cannot be read: ReadError"


def test_an_empty_archive_lacks_every_trajectory(valid):
  document, _ = valid

  errors = fmt.check_archive(
      document, io.BytesIO(builders.tar_gz([])), REFERENCE
  )

  assert only(errors) == (
      "the archive lacks 400 trajectories, for example"
      f" {min(document['tasks'])}"
  )


def test_at_most_forty_problems_of_an_archive_are_listed(valid, tmp_path):
  document, members = valid
  for task_id in members:
    members[task_id] += b" "

  errors = archive_errors(document, members, tmp_path)

  assert len(errors) == 40
  assert all(
      error.endswith("not the one the score file names") for error in errors
  )


def test_an_archive_with_failed_and_passed_cases_agrees_with_its_score_file(
    tmp_path,
):
  failing = {
      ST_TASK: ("dblevel", False),
      ST_FINAL_RESPONSE_TASK: ("final_response", False),
      IF_TASK: ("instruction", False),
  }
  records = []
  for task_id in (ST_TASK, ST_FINAL_RESPONSE_TASK, IF_TASK, MT_TASK):
    record = builders.result_record(task_id)
    if task_id in failing:
      builders.set_verdict(record, *failing[task_id])
    records.append(record)
  document, members = builders.submission(records)

  assert archive_errors(document, members, tmp_path) == []
  assert {
      task_id: task["passed"] for task_id, task in document["tasks"].items()
  } == {
      ST_TASK: False,
      ST_FINAL_RESPONSE_TASK: False,
      IF_TASK: False,
      MT_TASK: True,
  }


# ---------------------------------------------------------------------------
# The messages of a trajectory record, as the leaderboard checks them.
# ---------------------------------------------------------------------------


def test_a_trajectory_record_has_no_foreign_message_part():
  _, kept, _ = builders.archive_member(builders.result_record(IF_TASK))

  assert kept["trajectory"]
  assert fmt.foreign_message_part(kept) is None


@pytest.mark.parametrize(
    ("message", "reason"),
    [
        (
            {"type": "ai", "data": {"content": "Done.", "gemini_replay": {}}},
            "has the field 'gemini_replay'",
        ),
        ({"type": "note", "data": {}}, "has an unknown type"),
        ({"type": ["ai"], "data": {}}, "has an unknown type"),
        ({"number_of_messages": 1}, "is not a trajectory message"),
        (
            {
                "type": "ai",
                "data": {
                    "content": [{
                        "type": "thinking",
                        "thinking": "Hm.",
                        "signature": "s",
                    }]
                },
            },
            "has a content block that is not kept",
        ),
        (
            {"type": "ai", "data": {"content": [{"type": "image"}]}},
            "has a content block that is not kept",
        ),
        (
            {
                "type": "ai",
                "data": {
                    "content": "",
                    "tool_calls": [{"id": "1", "name": "n", "signature": "s"}],
                },
            },
            "has a tool call with fields that are not kept",
        ),
    ],
)
def test_a_message_part_that_a_trajectory_record_never_has_is_named(
    message, reason
):
  _, kept, _ = builders.archive_member(builders.result_record(IF_TASK))
  kept["trajectory"].append(message)

  position = len(kept["trajectory"])
  assert fmt.foreign_message_part(kept) == f"message {position} {reason}"


def test_trajectory_that_is_not_a_list_is_named():
  assert fmt.foreign_message_part({}) == "trajectory is not a list"


def test_reasoning_text_is_a_kept_field_of_a_model_message_only():
  model = {"type": "ai", "data": {"content": "", "reasoning_text": "Hm."}}
  user = {"type": "human", "data": {"content": "", "reasoning_text": "Hm."}}

  assert fmt.foreign_message_part({"trajectory": [model]}) is None
  assert fmt.foreign_message_part({"trajectory": [user]}) == (
      "message 1 has the field 'reasoning_text'"
  )


def test_an_archive_member_with_a_provider_field_is_reported(valid, tmp_path):
  document, members = valid

  def add_provider_field(record):
    record["trajectory"].append(
        {"type": "ai", "data": {"content": "Done.", "served_by": "x"}}
    )

  record = builders.replace_member(
      document, members, IF_TASK, add_provider_field
  )

  assert archive_errors(document, members, tmp_path) == [
      f"{IF_TASK}: message {len(record['trajectory'])} has the field"
      " 'served_by'"
  ]


def test_the_checks_of_a_task_are_accepted_in_any_order(valid):
  document, _ = valid
  task = document["tasks"][IF_TASK]
  task["checks"] = dict(reversed(list(task["checks"].items())))

  assert list(task["checks"]) != list(fmt.CHECKS)
  assert submission_errors(document) == []


@pytest.mark.parametrize("version", [True, 1.0, "1"])
def test_a_schema_version_that_is_not_the_integer_is_refused(valid, version):
  document, _ = valid
  document["schema_version"] = version

  assert only(submission_errors(document)) == (
      f"schema_version is {version!r}; this check reads version 1"
  )


def test_reasoning_details_come_before_the_other_provider_fields():
  kept = kept_message({
      "type": "ai",
      "data": {
          "content": "Looking.",
          "reasoning_details": [{"text": "From the details."}],
          "summary": [{"text": "From the summary."}],
          "responses_output": [
              {"type": "reasoning", "summary": [{"text": "From the output."}]}
          ],
      },
  })

  assert kept["data"]["reasoning_text"] == "From the details."


def test_a_model_id_is_lowercase_letters_digits_and_underscores():
  assert fmt.is_model_id("inkling_2_mini")
  for value in ("", "Inkling", "a-b", "a__b", "_a", "a" * 65, 7, None):
    assert not fmt.is_model_id(value), value


# ---------------------------------------------------------------------------
# The limit on one model request.
# ---------------------------------------------------------------------------


def test_a_result_file_that_states_no_limit_ran_under_the_default():
  assert fmt.model_call_timeout_of({}) == 240
  assert fmt.model_call_timeout_of({"model_call_timeout_seconds": None}) == 240
  assert fmt.model_call_timeout_of({"model_call_timeout_seconds": 1500}) == 1500
  for stated in (0, 3601, 240.0, "240", True):
    assert (
        fmt.model_call_timeout_of({"model_call_timeout_seconds": stated})
        is None
    ), stated


@pytest.mark.parametrize(
    "limits", [240, [], [1500, 240], [240, 240], [0], [3601], ["240"], [True]]
)
def test_limits_that_are_not_an_ascending_list_of_limits_are_refused(
    valid, limits
):
  document, _ = valid
  document["run"]["model_call_timeout_seconds"] = limits

  assert only(submission_errors(document)) == (
      "run.model_call_timeout_seconds must list, in ascending order, the"
      " limits on one model request that the cases ran under"
  )


def test_a_score_file_without_the_limits_is_refused(valid):
  document, _ = valid
  del document["run"]["model_call_timeout_seconds"]

  assert only(submission_errors(document)) == (
      "run lacks model_call_timeout_seconds"
  )


def test_the_limits_of_the_score_file_are_those_of_the_trajectories(
    valid, tmp_path
):
  document, members = valid
  builders.replace_member(
      document,
      members,
      IF_TASK,
      lambda record: record.update(model_call_timeout_seconds=1500),
  )

  # The score file still says every case ran under the default.
  assert archive_errors(document, members, tmp_path) == [
      "run.model_call_timeout_seconds does not list the limits the"
      " trajectories ran under (240, 1500)"
  ]
  document["run"]["model_call_timeout_seconds"] = [240, 1500]
  assert archive_errors(document, members, tmp_path) == []


def test_a_trajectory_with_a_limit_that_is_none_is_reported(valid, tmp_path):
  document, members = valid
  builders.replace_member(
      document,
      members,
      IF_TASK,
      lambda record: record.update(model_call_timeout_seconds=0),
  )

  assert archive_errors(document, members, tmp_path) == [
      f"{IF_TASK}: model_call_timeout_seconds is not a limit"
  ]


# ---------------------------------------------------------------------------
# The attempts of a task.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "attempts",
    [
        None,
        2,
        {"scored": 1},
        {"scored": 1, "skipped": 0, "other": 0},
        {"scored": 0, "skipped": 0},
        {"scored": 1, "skipped": -1},
        {"scored": 1.0, "skipped": 0},
        {"scored": True, "skipped": 0},
        {"scored": 1001, "skipped": 0},
    ],
)
def test_attempts_that_are_no_counts_are_refused(valid, attempts):
  document, _ = valid
  document["tasks"][IF_TASK]["attempts"] = attempts

  assert only(submission_errors(document)) == (
      f"tasks.{IF_TASK}.attempts must count the scored attempts (at least 1)"
      " and the skipped attempts of the task"
  )


def test_a_task_without_attempts_is_refused(valid):
  document, _ = valid
  del document["tasks"][IF_TASK]["attempts"]

  assert only(submission_errors(document)) == f"tasks.{IF_TASK} lacks attempts"


def test_the_tasks_that_were_run_again_are_counted_by_the_reason(valid):
  document, _ = valid
  tasks = document["tasks"]
  first, second, third = sorted(tasks)[:3]
  assert fmt.attempt_totals(tasks) == {
      "rerun_after_score": 0,
      "retried_after_skip": 0,
  }

  tasks[first]["attempts"] = {"scored": 3, "skipped": 0}
  tasks[second]["attempts"] = {"scored": 1, "skipped": 2}
  tasks[third]["attempts"] = {"scored": 2, "skipped": 1}

  assert fmt.attempt_totals(tasks) == {
      "rerun_after_score": 2,
      "retried_after_skip": 2,
  }
  assert submission_errors(document) == []


def test_the_attempts_of_a_task_are_no_part_of_its_trajectory(valid, tmp_path):
  # The archive holds the newest result of a task and says nothing about the
  # earlier attempts, so the counts do not make it disagree with a score file.
  document, members = valid
  document["tasks"][IF_TASK]["attempts"] = {"scored": 4, "skipped": 2}

  assert archive_errors(document, members, tmp_path) == []


# ---------------------------------------------------------------------------
# The settings of the action model.
# ---------------------------------------------------------------------------


def test_a_result_file_states_its_model_settings_in_its_identity():
  record = builders.result_record(IF_TASK)

  # The settings with a value, without what a submission leaves out.
  assert fmt.model_settings_of(record) == builders.MODEL_SETTINGS
  assert list(fmt.model_settings_of(record)) == [
      field
      for field in fmt.MODEL_SETTING_FIELDS
      if field in builders.MODEL_SETTINGS
  ]
  assert fmt.model_settings_of({}) == {}
  assert fmt.model_settings_of({"multiverse_inference_identity": None}) == {}


def test_a_trajectory_record_carries_the_model_settings_and_the_placement():
  _, kept, _ = builders.archive_member(builders.result_record(IF_TASK))

  assert kept["action_model_behavior"] == builders.MODEL_SETTINGS
  assert kept["developer_instruction_placement"] == "system"
  assert "multiverse_inference_identity" not in kept
  # Read again from the record of the archive, the settings are the same.
  assert fmt.model_settings_of(kept) == builders.MODEL_SETTINGS


def test_settings_are_listed_with_their_tasks_the_most_frequent_first():
  small = fmt.canonical_json({"context_window": 262144}).decode()
  large = fmt.canonical_json({"context_window": 524288}).decode()

  assert fmt.settings_groups({large: 10, small: 390}) == [
      {"tasks": 390, "settings": {"context_window": 262144}},
      {"tasks": 10, "settings": {"context_window": 524288}},
  ]
  assert fmt.settings_groups({}) == []


def two_windows(document, members, larger):
  """Give some tasks a larger context window, in the archive and the file."""
  for task_id in larger:
    builders.replace_member(
        document,
        members,
        task_id,
        lambda record: record["action_model_behavior"].update(
            context_window=524288
        ),
    )
  document["run"]["action_model_behavior"] = [
      {
          "tasks": len(members) - len(larger),
          "settings": dict(builders.MODEL_SETTINGS),
      },
      {
          "tasks": len(larger),
          "settings": {**builders.MODEL_SETTINGS, "context_window": 524288},
      },
  ]


def test_cases_run_under_two_context_windows_are_one_valid_entry(
    valid, tmp_path
):
  document, members = valid
  two_windows(document, members, sorted(members)[:10])

  assert submission_errors(document) == []
  assert archive_errors(document, members, tmp_path) == []


def test_the_listed_settings_must_be_those_of_the_trajectories(valid, tmp_path):
  document, members = valid
  two_windows(document, members, sorted(members)[:10])
  # The score file claims one more task under the larger window.
  document["run"]["action_model_behavior"][0]["tasks"] -= 1
  document["run"]["action_model_behavior"][1]["tasks"] += 1

  assert submission_errors(document) == []
  assert archive_errors(document, members, tmp_path) == [
      "run.action_model_behavior does not list the settings the trajectories"
      " ran under, with the number of tasks of each"
  ]


@pytest.mark.parametrize(
    "change",
    [
        lambda groups: groups.clear(),
        lambda groups: groups.append(groups[0]),
        lambda groups: groups[0].update(tasks=0),
        lambda groups: groups[0].update(tasks=True),
        lambda groups: groups[0].update(extra=1),
        lambda groups: groups[0]["settings"].update(api_key="k"),
        lambda groups: groups[0]["settings"].update(context_window={"a": 1}),
        lambda groups: groups[0]["settings"].update(name="x" * 201),
    ],
)
def test_settings_that_are_no_list_of_model_settings_are_refused(valid, change):
  document, _ = valid
  change(document["run"]["action_model_behavior"])

  assert (
      "run.action_model_behavior must list the settings of the agent model"
      " that the cases ran under, each with its number of tasks, the most"
      " frequent first"
  ) in submission_errors(document)


def test_settings_listed_least_frequent_first_are_refused(valid):
  document, members = valid
  two_windows(document, members, sorted(members)[:10])
  document["run"]["action_model_behavior"].reverse()

  assert only(submission_errors(document)) == (
      "run.action_model_behavior must list the settings of the agent model"
      " that the cases ran under, each with its number of tasks, the most"
      " frequent first"
  )


def test_the_settings_must_cover_the_tasks_of_the_score_file(valid):
  document, _ = valid
  document["run"]["action_model_behavior"][0]["tasks"] -= 1

  assert only(submission_errors(document)) == (
      "run.action_model_behavior does not cover the tasks of the score file:"
      " its numbers of tasks must add up to their number"
  )


@pytest.mark.parametrize("placement", [None, "developer", 1])
def test_a_placement_that_is_neither_message_is_refused(valid, placement):
  document, _ = valid
  document["run"]["developer_instruction_placement"] = placement

  assert only(submission_errors(document)) == (
      "run.developer_instruction_placement must be 'system' or 'user'"
  )


def test_a_trajectory_under_another_placement_is_reported(valid, tmp_path):
  document, members = valid
  builders.replace_member(
      document,
      members,
      IF_TASK,
      lambda record: record.update(developer_instruction_placement="user"),
  )

  assert archive_errors(document, members, tmp_path) == [
      f"{IF_TASK}: developer_instruction_placement differs from the one the"
      " score file states for the run"
  ]
