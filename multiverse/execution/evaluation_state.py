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

"""Mutable per-process state populated while one task is evaluated."""

# The evaluation worker handles one task at a time, so this process-local
# record is reset and populated for that task before it crosses the immutable
# ExecutionRecord boundary.
evaluation_data = {
    "case_description": None,
    "trajectory": None,
    "initial_db_state": None,
    "final_db_state": None,
    "gold_db_diff": None,
    "gold_final_db_state": None,
    "reference_response": None,
    # Agent's final response text, compared against reference_response by
    # the final response verifier in the post-hoc evaluation phase.
    "final_response_text": None,
    "db_diff": None,
    "number_of_tool_calls": 0,
    "number_of_model_calls": 0,
    # Token usage of the agent's model calls, summed over the task; None when
    # no call reported any (end-user harnesses, or a task that never ran).
    "agent_token_usage": None,
    # Token usage of the user simulator's model calls, summed over the task;
    # zero calls in a single-turn task.
    "user_simulator_token_usage": None,
    # verifier_token_usage is a scoring output: scoring adds it (see
    # score_outputs.VERIFIER_OUTPUT_KEYS), so an unscored result has none.
    # Conversation turns: 1 for ST, the number of action-agent turns for MT.
    "number_of_turns": None,
    # Wall-clock minutes spent in user-sim/action-agent work. Measurement only;
    # evaluation/assertion time is excluded and no score is time-capped.
    "time_taken_minutes": None,
    "agent_model_supports_thinking": False,
    "verifier_dblevel_output_text": None,
    "verifier_dblevel_error": None,
    "verifier_final_response_output_text": None,
    "verifier_final_response_error": None,
    "query": None,
    "available_services": None,
    "sample_id": None,
    # Machine-readable skip authority captured from a trusted exception or
    # provider/control envelope while its type is still available.
    "failure_disposition": None,
    "final_assertion_verdict": None,
    "setup_errors": None,
    "final_assertion_errors": None,
    "developer_instructions": None,
    "developer_instruction_text": None,
    # Which message carried the developer instructions: "system" (default)
    # or "user". Otherwise unrecoverable from a finished result.
    "developer_instruction_placement": None,
    # Harness runs only: hashes and booleans proving this sample's developer
    # instructions reached the harness's own system prompt. Never prompt text.
    "developer_instruction_injection": None,
    # The limit on one model request, in seconds, that the case ran under.
    "model_call_timeout_seconds": None,
    "verifier_instruction_output_text": None,
    "verifier_instruction_error": None,
    "api_version": None,
    "context_description": None,
    "global_context_variables": None,
    "rubrics": None,
    "assertion_code": None,
    "assertion_failing_line": None,
    # How the run terminated, orthogonal to pass/fail and to `skipped`.
    # One of: "completed", "model_call_budget", "json_decode",
    # "context_window", "content_filter", "output_limit", "policy_block",
    # "malformed", or the kind of a typed skip ("transient_infra",
    # "setup_infra", "security_failure"). `skipped` stays reserved for
    # infra/security-only; model-call cap exhaustion, malformed tool-call JSON
    # ("json_decode") and context-window overflow ("context_window") are all
    # real agent failures. Set in engine.py at the skip-classification site.
    "termination_reason": None,
}


def convert_tuple_keys(obj):
  """
  Recursively convert all tuple keys in dicts to string keys joined by '::'.
  Handles nested dicts and lists.
  """
  if isinstance(obj, dict):
    new_dict = dict()
    for k, v in obj.items():
      # Convert tuple keys to string
      if isinstance(k, tuple):
        new_key = ":".join(str(x) for x in k)
      else:
        new_key = k
      new_dict[new_key] = convert_tuple_keys(v)
    return new_dict
  elif isinstance(obj, list):
    return [convert_tuple_keys(item) for item in obj]
  else:
    if hasattr(obj, "_data"):
      return obj._data
    return obj
