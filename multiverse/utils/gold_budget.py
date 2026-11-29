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

"""Gold-trajectory token and cost estimation helpers.

Walks the gold trajectory as a conversation and replays the per-call billing
the way the real agents are billed (every LLM call re-sends the full prior
context, so input grows across the task).

This module is the single source of truth for that walk; tools/
estimate_dataset_cost.py imports `simulate_trajectory` / `build_prefix_strings`
from here rather than re-implementing it.

Token counting uses the selected model's tokenizer when available (see
utils.token_counting): Claude/Gemini via count_tokens APIs and OpenAI via
offline tiktoken. These estimates are for planning/reporting only; the
benchmark runtime does not terminate tasks based on token totals.
"""

from __future__ import annotations

import json
from typing import Any
from typing import Callable
from typing import Dict
from typing import Tuple

from multiverse.schema.task_schema import gold_tool_call_count
from multiverse.schema.task_schema import normalize_task


def _fc_tokens(fc: Dict[str, Any], count: Callable[[str], int]) -> int:
  """On-wire size of one tool call: name + JSON-encoded arguments."""
  name = fc.get("name", "")
  args = fc.get("arguments", {})
  return count(f"{name}({json.dumps(args, default=str)})")


def _fcr_tokens(fc: Dict[str, Any], count: Callable[[str], int]) -> int:
  """One tool-response payload — the gold trajectory stores it under
  arguments.result as a stringified value."""
  args = fc.get("arguments", {})
  result = args.get("result", args)
  return count(
      result if isinstance(result, str) else json.dumps(result, default=str)
  )


# === Fixed prefix (system prompt + tool schemas, re-billed every call) ======
# Cache the prefix *strings* (not the token count) keyed by toolset etc., so
# building them — the slow part — happens once and is shared between a
# recording warm-pass and the real counting pass.
_PREFIX_STR_CACHE: Dict[Tuple, Tuple[str, str]] = {}


def build_prefix_strings(
    task: Dict[str, Any],
    model_name: str,
    is_multiturn: bool,
    schemas_dir,
) -> Tuple[str, str]:
  """Build the per-call fixed-prefix strings: (system_prompt, schema_json).

  These are re-sent on every LLM call. Counting them is the caller's job (so
  the same strings can be counted by either a recording or a real counter).
  """
  # Imports kept local so this module doesn't pull in the orchestration's
  # heavy deps unless actually used.
  from multiverse.execution.prompt_composition import build_action_system_prompt
  from multiverse.execution.schema_processing import SchemaProcessor
  from multiverse.utils.file_utils import read_json_file

  task = normalize_task(task)
  env_config = task.get("environment_config", {}) or {}
  user_sim = task.get("user_simulation_metadata", {}) or {}

  modules = tuple(
      sorted(
          item["connector"].lower()
          for item in env_config.get("available_services") or []
          if item.get("connector")
      )
  )
  dev_block = env_config.get("developer_instruction") or {}
  dev_text = (
      dev_block.get("instruction_text", "")
      if isinstance(dev_block, dict)
      else ""
  )
  global_ctx = user_sim.get("global_context_variables", "") or ""

  cache_key = (
      modules,
      dev_text,
      global_ctx,
      is_multiturn,
      model_name,
      str(schemas_dir),
  )
  if cache_key in _PREFIX_STR_CACHE:
    return _PREFIX_STR_CACHE[cache_key]

  system_text = build_action_system_prompt(
      is_multiturn=is_multiturn,
      is_cursor=False,
      model_name=model_name,
      developer_instruction_text=dev_text or None,
      global_context_variables=global_ctx or None,
  )
  schema_model = "gemini_3_1_pro_high" if "gemini" in model_name else "claude"
  processor = SchemaProcessor()
  schemas = []
  for module_name in modules:
    data = read_json_file(str(schemas_dir / f"{module_name}.json"))
    schemas.extend(processor.transform_schema(data, module_name, schema_model))
  schema_json = json.dumps(schemas, default=str)

  _PREFIX_STR_CACHE[cache_key] = (system_text, schema_json)
  return system_text, schema_json


# === Gold-trajectory billing simulation =====================================
def simulate_trajectory(
    task: Dict[str, Any],
    *,
    count: Callable[[str], int],
    system_text: str,
    schema_json: str,
    harness_overhead: int = 0,
) -> Dict[str, Any]:
  """Walk the gold trajectory and accumulate billed input / output tokens.

  Pure given `count`: every string is sized through it, so the same walk
  serves a recording dry-pass and the real counting pass.

  Billing model:
    - model_calls estimates agent model requests. tool_calls reports the
      gold trajectory’s tool-call count when known.
    - Each LLM call is billed `prefix + conv` where `prefix` is the fixed
      prefix (system prompt + tool schemas + harness overhead) and `conv` is
      the running token size of everything after it.
    - Consecutive function_call steps = one model turn (parallel calls).
    - `thought` steps count as output of the model turn they belong to and
      stay in `conv` afterwards.
    - The leading embedded system-prompt text step is skipped (covered by
      `prefix`).
  """
  prefix = count(system_text) + count(schema_json) + harness_overhead

  task = normalize_task(task)
  gold = task["gold_trajectories"][0]
  steps = gold.get("steps", []) or []

  conv = 0  # running token size of the post-prefix conversation
  prefix_billed = 0  # sum of fixed-prefix tokens across all calls
  conv_billed = 0  # sum of post-prefix context across all calls
  output = 0  # model output tokens (thinking + tool calls + agent text)
  thinking = 0  # subset of `output` that is `thought`-step content
  model_calls = 0
  pending_thought = 0  # thinking awaiting attribution to its model turn

  def bill_call():
    nonlocal prefix_billed, conv_billed, model_calls
    prefix_billed += prefix
    conv_billed += conv
    model_calls += 1

  def emit(out_tokens: int):
    """Record model output: bill it and keep it in the growing context."""
    nonlocal output, conv
    output += out_tokens
    conv += out_tokens

  def flush_thought():
    """Bill thinking not attached to a turn as its own model call."""
    nonlocal pending_thought
    if pending_thought:
      bill_call()
      emit(pending_thought)
      pending_thought = 0

  i = 0
  first = True
  while i < len(steps):
    step = steps[i]
    kind = next(iter(step), None)

    if kind == "thought":
      first = False
      t = count(step["thought"].get("content", ""))
      thinking += t
      pending_thought += t  # attributed to the next model turn
      i += 1

    elif kind == "text":
      text = step["text"]
      role = text.get("role", "")
      content = text.get("content", "")
      # Skip the embedded system prompt (first text, no USER/AGENT role).
      if first and role not in ("USER", "AGENT"):
        first = False
        i += 1
        continue
      first = False
      if role == "AGENT":
        bill_call()  # model produced this text
        emit(count(content) + pending_thought)
        pending_thought = 0
      else:  # USER / unspecified context
        flush_thought()  # orphan thinking -> own call
        conv += count(content)
      i += 1

    elif kind == "function_call":
      # Collapse a run of consecutive calls into one model turn.
      first = False
      bill_call()
      turn_out = pending_thought  # thinking that led to these calls
      pending_thought = 0
      while i < len(steps) and "function_call" in steps[i]:
        turn_out += _fc_tokens(steps[i]["function_call"], count)
        i += 1
      emit(turn_out)

    elif kind == "function_call_response":
      first = False
      flush_thought()  # orphan thinking -> own call
      conv += _fcr_tokens(step["function_call_response"], count)
      i += 1

    else:
      i += 1

  flush_thought()  # trailing thinking, if any

  return {
      "model_calls": model_calls,
      "prefix_billed": prefix_billed,
      "conv_billed": conv_billed,
      "input_tokens": prefix_billed + conv_billed,
      "output_tokens": output,
      "thinking_tokens": thinking,
      "step_count": gold.get("step_count"),
      "tool_calls": gold_tool_call_count(gold),
  }
