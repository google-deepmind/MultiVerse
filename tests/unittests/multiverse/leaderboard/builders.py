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

"""Small result files, evaluation folders and submissions for the tests."""

import io
import json
import os
from pathlib import Path
import tarfile

from multiverse.leaderboard import submission_format as fmt

REFERENCE_PATH = (
    Path(__file__).resolve().parents[4]
    / "multiverse"
    / "leaderboard"
    / "reference"
    / "v1.1.0.validation.json"
)
REFERENCE = json.loads(REFERENCE_PATH.read_text(encoding="utf-8"))

RUN_TS = "20261128_120000_000000-0badc0de"
EARLIER_RUN_TS = "20261127_090000_000000-0badc0de"
COMMIT = "1f" * 20
EARLIER_COMMIT = "2e" * 20
SCORED_AT = "2026-11-28T12:30:00.000000Z"
# The model of the results, as a result file names it (`model_name`) and as
# an outcome report does (`model_dir`).
MODEL_DIR = "trial-model"
MODEL_URL = "https://example.org/trial-model"
# What a result file records about its action model, and the part of it that
# a submission states. The record also holds settings a submission leaves out.
MODEL_BEHAVIOR = {
    "effective_policy_version": 5,
    "name": "trial-model-001",
    "provider": "vllm",
    "transport": "vllm",
    "context_window": 262144,
    "max_input_tokens": None,
    "max_tokens": 32768,
    "supports_sampling": True,
    "default_temperature": 1.0,
    "supports_thinking": True,
    "thinking_level": "HIGH",
    "thinking_budget_tokens": None,
    "vllm_profile": "local",
    "openclaw_gateway_template": "flash",
}
MODEL_SETTINGS = {
    "name": "trial-model-001",
    "provider": "vllm",
    "transport": "vllm",
    "context_window": 262144,
    "max_tokens": 32768,
    "supports_sampling": True,
    "default_temperature": 1.0,
    "supports_thinking": True,
    "thinking_level": "HIGH",
    "vllm_profile": "local",
}
ACTION_MODEL = "trial_model"
MODEL_NAME = "Trial Model"
ENTRY_ID = "trial_model-bare"
# What one case of `result_record` reports as its token usage.
TOKEN_USAGE = {"input_tokens": 30, "output_tokens": 12, "total_tokens": 42}
USER_SIMULATOR_TOKEN_USAGE = {
    "input_tokens": 20,
    "output_tokens": 5,
    "total_tokens": 25,
}
VERIFIER_TOKEN_USAGE = {
    "input_tokens": 50,
    "output_tokens": 9,
    "total_tokens": 59,
}


def task_ids_of(setting, reference=REFERENCE):
  """Return the validation tasks of one setting, in a fixed order."""
  return sorted(
      task_id
      for task_id, task in reference["tasks"].items()
      if task["setting"] == setting
  )


def task_with(setting, checks, reference=REFERENCE):
  """Return one task of a setting to which exactly these verifiers apply."""
  wanted = [fmt.FINAL_ASSERTION, *checks]
  return next(
      task_id
      for task_id in task_ids_of(setting, reference)
      if reference["tasks"][task_id]["checks"] == wanted
  )


def trajectory():
  """Return a short trajectory with what a real one carries besides messages."""
  return [
      {"type": "system", "data": {"content": "You are an assistant."}},
      {"type": "human", "data": {"content": "USER_QUERY: send the note"}},
      {
          "type": "ai",
          "data": {
              "content": [
                  {"type": "thinking", "thinking": "Plan.", "signature": "s1"},
                  {"type": "text", "text": "Sending it."},
                  {
                      "type": "tool_use",
                      "id": "call_1",
                      "name": "mail_send",
                      "input": {"to": "ana@example.org"},
                  },
              ],
              "tool_calls": [{
                  "id": "call_1",
                  "name": "mail_send",
                  "args": {"to": "ana@example.org"},
                  "signature": "EvsUCvgUAWkUfRNG",
              }],
              "usage_metadata": {
                  "input_tokens": 20,
                  "output_tokens": 8,
                  "total_tokens": 28,
              },
              "finish_reason": "tool_calls",
              "terminal_outcome": None,
              "gemini_replay": {"parts": [{"thought_signature": "opaque"}]},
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
              "served_by": "provider-7",
          },
      },
      # The last entry of a real trajectory: a summary without a `type`.
      {
          "final_assertion_passed": True,
          "tool_call_results": [{"name": "mail_send", "response": "ok"}],
      },
  ]


def set_verdict(record, verifier, outcome, votes=None):
  """Give one verifier of a result file a verdict and the votes behind it.

  `outcome` None marks the verifier as not applicable. `votes` defaults to
  three passes of which two agree with the verdict.
  """
  for suffix in ("verdict", "output_text", "majority_vote_verdict_representer"):
    record.pop(f"verifier_{verifier}_{suffix}", None)
  for vote in record["verifier_votes"]:
    vote.pop(verifier, None)
  if outcome is None:
    record["verifier_dimension_status"][verifier] = "not_applicable"
    return record
  votes = [outcome, outcome, not outcome] if votes is None else list(votes)
  record["verifier_dimension_status"][verifier] = "scored"
  record[f"verifier_{verifier}_verdict"] = outcome
  record[f"verifier_{verifier}_output_text"] = "Justification: trial."
  record[f"verifier_{verifier}_majority_vote_verdict_representer"] = next(
      (
          voter_id
          for voter_id, verdict in enumerate(votes, 1)
          if verdict is outcome
      ),
      None,
  )
  while len(record["verifier_votes"]) < len(votes):
    record["verifier_votes"].append(
        {"voter_id": len(record["verifier_votes"]) + 1}
    )
  for vote, vote_outcome in zip(record["verifier_votes"], votes):
    vote[verifier] = {
        "output_text": "Justification: trial.",
        "verdict": vote_outcome,
    }
  return record


def result_record(task_id, position=1, *, reference=REFERENCE, **fields):
  """Return a minimal result file of a passed case of one validation task.

  The verifiers that apply to the task are the ones the reference lists.
  `fields` replace top-level fields.
  """
  known = reference["tasks"][task_id]
  record = {
      "schema_version": 1,
      "sample_id": f"{position:05d}_{task_id}",
      "model_name": MODEL_DIR,
      "agent": "bare_harness_agent",
      "api_version": reference["api_version"],
      "user_simulator_model": reference["user_simulator_model"],
      "verifier_model": reference["verifier_model"],
      "scored_at": SCORED_AT,
      "multiverse_inference_identity": {
          "schema_version": 2,
          "dataset_sha256": reference["datasets"][known["setting"]]["sha256"],
          "tool_version": reference["api_version"],
          "harness": None,
          "agent": "bare_harness_agent",
          "action_model": ACTION_MODEL,
          "resolved_model_name": "trial-model-001",
          "user_simulator_model": reference["user_simulator_model"],
          "max_model_calls_allowed": reference["max_model_calls_allowed"],
          "action_model_behavior": dict(MODEL_BEHAVIOR),
      },
      "developer_instruction_placement": "system",
      "multiverse_scoring_identity": {
          "schema_version": 2,
          "agent": "bare_harness_agent",
          "harness": None,
          "action_model": ACTION_MODEL,
          "resolved_model_name": "trial-model-001",
          "verifier_model": reference["verifier_model"],
          "scoring_semantics": {
              "schema_version": 4,
              "number_of_verifier_votes": reference["number_of_verifier_votes"],
          },
      },
      "contamination_canary": "canary of the task",
      # Copies of the task, which an archive leaves out.
      "query": "Send the note to Ana.",
      "case_description": "The note reaches Ana.",
      "rubrics": {"DB": ["A mail to Ana exists."]},
      "assertion_code": "assert True",
      # Database states, which an archive leaves out.
      "initial_db_state": {"mail": {"sent": []}},
      "final_db_state": {"mail": {"sent": ["note"]}},
      "gold_final_db_state": {"mail": {"sent": ["note"]}},
      "db_diff": '[{"path": ["mail", "sent", 0]}]',
      "trajectory": trajectory(),
      "final_response_text": "The note is sent.",
      "termination_reason": "completed",
      "number_of_model_calls": 2,
      "number_of_tool_calls": 1,
      "number_of_turns": 1,
      "agent_token_usage": dict(TOKEN_USAGE),
      "user_simulator_token_usage": dict(USER_SIMULATOR_TOKEN_USAGE),
      "verifier_token_usage": dict(VERIFIER_TOKEN_USAGE),
      "time_taken_minutes": 0.25,
      "final_assertion_verdict": True,
      "final_assertion_errors": [],
      "assertion_failing_line": None,
      "setup_errors": None,
      "verifier_dimension_status": {},
      "verifier_votes": [{"voter_id": 1}, {"voter_id": 2}, {"voter_id": 3}],
  }
  for verifier in fmt.VERIFIERS:
    set_verdict(record, verifier, True if verifier in known["checks"] else None)
  record.update(fields)
  return record


def archive_member(record, reference=REFERENCE):
  """Return (task id, trajectory record, its bytes) of one result file."""
  task_id = fmt.task_id_of(record["sample_id"])
  setting = reference["tasks"][task_id]["setting"]
  kept = fmt.trajectory_record(record, task_id, setting, {})
  return task_id, kept, fmt.canonical_json(kept)


def submission(records=None, reference=REFERENCE):
  """Return (score file, archive members) of a submission without an archive.

  Built from the format alone, so the checks can be tested without the code
  that reads evaluation folders. `records` defaults to a passed case of every
  validation task. `trajectories` describes an archive that `with_archive`
  writes.
  """
  if records is None:
    records = [result_record(task_id) for task_id in sorted(reference["tasks"])]
  tasks, members = {}, {}
  for record in records:
    task_id, kept, data = archive_member(record, reference)
    tasks[task_id] = fmt.task_entry(kept, kept["setting"], data)
    tasks[task_id]["attempts"] = {"scored": 1, "skipped": 0}
    members[task_id] = data
  document = {
      "format": fmt.FORMAT,
      "schema_version": fmt.SCHEMA_VERSION,
      "release": reference["release"],
      "split": reference["split"],
      "entry": {
          "id": ENTRY_ID,
          "model": {
              "id": "trial_model",
              "name": MODEL_NAME,
              "developer": "Trial Lab",
              "access": "open",
              "url": MODEL_URL,
          },
          "harness": "bare",
          "submitter": {"name": "Trial Lab", "url": "https://example.org"},
          "submitted_on": "2026-11-28",
      },
      "run": {
          "api_version": reference["api_version"],
          "agent": "bare_harness_agent",
          "action_model": ACTION_MODEL,
          "resolved_model_name": "trial-model-001",
          "user_simulator_model": reference["user_simulator_model"],
          "verifier_model": reference["verifier_model"],
          "number_of_verifier_votes": reference["number_of_verifier_votes"],
          "max_model_calls_allowed": reference["max_model_calls_allowed"],
          "model_call_timeout_seconds": [
              fmt.DEFAULT_MODEL_CALL_TIMEOUT_SECONDS
          ],
          "action_model_behavior": [
              {"tasks": len(tasks), "settings": dict(MODEL_SETTINGS)}
          ],
          "developer_instruction_placement": "system",
          "datasets": {
              setting: reference["datasets"][setting]["sha256"]
              for setting in fmt.SETTINGS
          },
          "completed_at": SCORED_AT,
      },
      "tasks": tasks,
      "summary": fmt.summary_of(tasks),
      "trajectories": {"sha256": "0" * 64, "bytes": 1},
  }
  return document, members


def with_archive(document, members, folder):
  """Write the archive of a submission; return its path.

  Records the sha256 and the size of the archive in the score file.
  """
  path = os.path.join(str(folder), document["entry"]["id"] + fmt.ARCHIVE_SUFFIX)
  fmt.write_archive(path, document["entry"]["id"], members)
  data = Path(path).read_bytes()
  document["trajectories"]["sha256"] = fmt.sha256_hex(data)
  document["trajectories"]["bytes"] = len(data)
  return path


def replace_member(document, members, task_id, change):
  """Change the trajectory of one task and name the new bytes in the score file.

  `change` edits the trajectory record in place. The verdicts of the score
  file stay as they were, so a test can make the two disagree.
  """
  record = json.loads(members[task_id])
  change(record)
  members[task_id] = fmt.canonical_json(record)
  document["tasks"][task_id]["trajectory_sha256"] = fmt.sha256_hex(
      members[task_id]
  )
  return record


def tar_gz(entries):
  """Return a tar.gz made of (name, bytes) pairs or of ready TarInfo objects."""
  buffer = io.BytesIO()
  with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
    for entry in entries:
      if isinstance(entry, tarfile.TarInfo):
        archive.addfile(entry)
      else:
        name, data = entry
        info = tarfile.TarInfo(name)
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))
  return buffer.getvalue()


def write_result(eval_dir, record, *, run_ts=RUN_TS):
  """Write one result file of an evaluation folder; return its path."""
  folder = Path(eval_dir)
  folder.mkdir(parents=True, exist_ok=True)
  path = folder / f"{record['sample_id']}.{run_ts}.json"
  path.write_text(json.dumps(record), encoding="utf-8")
  return path


def write_metadata(eval_dir, runs):
  """Write `run_metadata.json`: the newest invocation and all under `runs`."""
  Path(eval_dir).mkdir(parents=True, exist_ok=True)
  metadata = {**runs[-1], "runs": runs}
  path = Path(eval_dir) / "run_metadata.json"
  path.write_text(json.dumps(metadata), encoding="utf-8")
  return path


def invocation(run_ts=RUN_TS, commit=COMMIT, dirty=False):
  """Return what `run_metadata.json` records about one invocation."""
  return {"run_ts": run_ts, "git_commit": commit, "git_dirty": dirty}


def write_evaluation(
    root,
    setting,
    *,
    name=None,
    task_ids=None,
    run_ts=RUN_TS,
    commit=COMMIT,
    dirty=False,
    change=None,
    reference=REFERENCE,
):
  """Write a finished evaluation of one setting; return the path of its folder.

  `task_ids` defaults to every validation task of the setting. `change` edits
  each result file before it is written.
  """
  eval_dir = Path(root) / (name or f"trial-{setting}")
  if task_ids is None:
    task_ids = task_ids_of(setting, reference)
  for position, task_id in enumerate(task_ids, start=1):
    record = result_record(task_id, position, reference=reference)
    if change is not None:
      change(record)
    write_result(eval_dir, record, run_ts=run_ts)
  write_metadata(eval_dir, [invocation(run_ts, commit, dirty)])
  return str(eval_dir)


def write_evaluations(root, per_setting=None, **options):
  """Write one evaluation per setting; return the four folders.

  `per_setting` limits every evaluation to its first tasks, for the tests that
  do not need a complete submission.
  """
  return [
      write_evaluation(
          root,
          setting,
          task_ids=(
              None
              if per_setting is None
              else task_ids_of(setting)[:per_setting]
          ),
          **options,
      )
      for setting in fmt.SETTINGS
  ]
