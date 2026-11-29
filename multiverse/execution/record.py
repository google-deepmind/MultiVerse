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

"""Build the immutable execution record and its canonical model history."""

import copy
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any
from typing import Dict
from typing import List
from typing import Mapping
from typing import Optional

from multiverse.providers.messages import sum_usage
from multiverse.providers.messages import USAGE_TOKEN_FIELDS


@dataclass(frozen=True)
class ExecutionRecord:
  """Defensive snapshot returned across the execution/persistence boundary."""

  data: Mapping[str, Any]

  def __post_init__(self) -> None:
    snapshot = copy.deepcopy(dict(self.data))
    object.__setattr__(self, "data", MappingProxyType(snapshot))

  def to_dict(self) -> Dict[str, Any]:
    """Return a mutable copy for deterministic result preparation."""
    return copy.deepcopy(dict(self.data))


def tool_call_results_from_history(history: List) -> List[Dict[str, Any]]:
  """Pair the terminal execution record's tool calls with their responses.

  Pairs each `ai` message tool_call with its `tool` message response by id.
  The viewer pairs tool calls to responses via this list, so the serialized
  conversation is the sole source and every call there must be represented.
  """
  responses: Dict[Any, Any] = {}
  for msg in history or []:
    if isinstance(msg, dict) and msg.get("type") == "tool":
      data = msg.get("data", {}) or {}
      responses[data.get("tool_call_id")] = data.get("content")
  calls = []
  for msg in history or []:
    if isinstance(msg, dict) and msg.get("type") == "ai":
      for tc in (msg.get("data", {}) or {}).get("tool_calls", []) or []:
        calls.append({
            "id": tc.get("id"),
            "name": tc.get("name"),
            "args": tc.get("args"),
            "response": responses.get(tc.get("id")),
        })
  return calls


def step_and_tool_call_counts_from_history(history: List) -> tuple[int, int]:
  """Return (number_of_steps, number_of_tool_calls) derived from history.

  Same single-source-of-truth pattern as ``tool_call_results_from_history``:
  number_of_steps = count of `ai` messages, number_of_tool_calls = total
  tool_calls across them. The serialized conversation is the authoritative
  record, including harness trajectories recovered after a timeout.
  """
  steps = 0
  tool_call_count = 0
  seen_v2_turns = set()
  for msg in history or []:
    if isinstance(msg, dict) and msg.get("type") == "ai":
      data = msg.get("data", {}) or {}
      if not isinstance(data, dict):
        steps += 1
        continue
      if data.get("trace_projection_version") == 2:
        native_turn = (
            data.get("native_turn_index"),
            data.get("native_turn_id"),
        )
        if (
            data.get("projection_role") == "native_turn_start"
            and native_turn not in seen_v2_turns
        ):
          seen_v2_turns.add(native_turn)
          steps += 1
      else:
        steps += 1
      tool_call_count += len(data.get("tool_calls", []) or [])
  return steps, tool_call_count


def agent_token_usage_from_history(history: List) -> Optional[Dict[str, Any]]:
  """Return the token usage of the agent's model calls, summed over history.

  The bare harness attaches the usage its provider reported to the `ai`
  message of each call, so the sum always agrees with the logged trajectory.
  The messages an end-user harness returns carry no usage, and a history
  without any gives None: unknown, not zero. Calls that were retried after a
  failure are not in the history and are not counted.
  """
  return sum_usage(
      msg["data"].get("usage_metadata")
      for msg in history or []
      if isinstance(msg, dict)
      and msg.get("type") == "ai"
      and isinstance(msg.get("data"), dict)
  )


def token_usage_of_calls(usages: List) -> Optional[Dict[str, Any]]:
  """Return the token usage of model calls that `collect_usage` gathered.

  The same fields as `agent_token_usage`. No call at all gives zero calls and
  zero tokens; calls of which none reported usage give None: unknown, not
  zero.
  """
  if not usages:
    return {
        "number_of_model_calls_with_token_usage": 0,
        **{name: 0 for name in USAGE_TOKEN_FIELDS},
    }
  return sum_usage(usages)


def create_execution_result_object(
    chat_history: List,
    program_execution: int,
    final_assertion_passed: bool,
    final_assertion_errors: List,
    tool_call_results: List,
    db_setup_errors: str = None,
    time: str = None,
    other_errors: str = None,
) -> Dict[str, Any]:
  chat_history = chat_history or []
  tool_call_results = tool_call_results or []
  return {
      "no_of_executions": program_execution,
      "number_of_messages": len(chat_history),
      "execution_successful": final_assertion_passed,
      "final_assertion_errors": final_assertion_errors,
      "tool_call_results": tool_call_results,
      "number_of_tool_calls": len(tool_call_results),
      "db_setup_errors": db_setup_errors,
      "time_taken": time or "00:00 minutes",
      "other_errors": other_errors,
  }


def build_execution_history(
    chat_history: List,
    *,
    program_execution: int,
    final_assertion_passed: bool,
    final_assertion_errors: List,
    elapsed_time: str,
    model_execution_error: str = None,
) -> List[Dict[str, Any]]:
  """Build the agent trajectory without writing any files."""
  history = list(chat_history or [])
  if model_execution_error:
    history.append({
        "type": "system",
        "data": {
            "content": f"[run aborted] {model_execution_error}",
        },
    })

  tool_call_results = tool_call_results_from_history(history)
  history.append(
      create_execution_result_object(
          chat_history=history,
          program_execution=program_execution,
          final_assertion_passed=final_assertion_passed,
          final_assertion_errors=final_assertion_errors,
          tool_call_results=tool_call_results,
          db_setup_errors=None,
          time=elapsed_time,
          other_errors=model_execution_error,
      )
  )
  return history
