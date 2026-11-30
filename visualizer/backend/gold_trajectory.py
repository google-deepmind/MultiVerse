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

"""Normalize the gold trajectory steps of a task for the frontend.

A step holds exactly one of text/code/thought (TextStep{content,role},
CodeStep{code,code_output}) or function_call / function_call_response
(FunctionCall{name,arguments}). Responses carry
arguments={"result": "<python-repr string>"}.

Calls and responses are paired by name in FIFO order (parallel call bursts
are answered later, so a name queue is required, not adjacency).
"""

import ast
from typing import Any


def parse_result(raw: Any) -> Any:
  """Python-repr result string -> data; leaves anything else untouched."""
  if not isinstance(raw, str):
    return raw
  try:
    return ast.literal_eval(raw)
  except (ValueError, SyntaxError):
    return raw


def normalize_steps(gold_trajectory: dict) -> list[dict]:
  """Steps -> [{kind, index, ...}] with responses folded into their calls."""
  steps = gold_trajectory.get("steps", [])
  out: list[dict] = []
  # name -> queue of normalized call entries still awaiting a response
  pending: dict[str, list[dict]] = {}

  for i, step in enumerate(steps):
    if not isinstance(step, dict) or not step:
      continue
    kind = next(iter(step.keys()))
    body = step[kind] or {}

    if kind in ("text", "thought"):
      content = body.get("content") or body.get("text") or ""
      if not content.strip():
        continue
      role = (body.get("role") or "").upper() or None
      # Samples mark the system prompt UNSPECIFIED_ROLE; infer from content.
      if kind == "text" and content.lstrip().startswith("# SYSTEM"):
        role = "SYSTEM"
      out.append({
          "kind": kind,
          "index": i,
          "role": role,
          "content": content,
      })
    elif kind == "code":
      out.append({
          "kind": "code",
          "index": i,
          "code": body.get("code") or "",
          "code_output": body.get("code_output") or "",
      })
    elif kind == "function_call":
      name = body.get("name") or ""
      entry = {
          "kind": "tool_call",
          "index": i,
          "name": name,
          "arguments": body.get("arguments") or {},
          "response_index": None,
          "result": None,
          "result_raw": None,
      }
      out.append(entry)
      pending.setdefault(name, []).append(entry)
    elif kind == "function_call_response":
      name = body.get("name") or ""
      raw = (body.get("arguments") or {}).get("result")
      queue = pending.get(name) or []
      if queue:
        entry = queue.pop(0)
        entry["response_index"] = i
        entry["result_raw"] = raw
        entry["result"] = parse_result(raw)
      else:
        # Orphan response (no matching call) — surface it rather than drop it.
        out.append({
            "kind": "tool_response",
            "index": i,
            "name": name,
            "result_raw": raw,
            "result": parse_result(raw),
        })

  return out


def gold_trajectory_payload(
    sample: dict, gold_trajectory_index: int = 0
) -> dict:
  gts = sample.get("gold_trajectories") or []
  if not gts:
    return {"gold_trajectory_index": 0, "gold_trajectory_count": 0, "steps": []}
  gold_trajectory_index = max(0, min(gold_trajectory_index, len(gts) - 1))
  gt = gts[gold_trajectory_index]
  return {
      "gold_trajectory_index": gold_trajectory_index,
      "gold_trajectory_count": len(gts),
      "final_response": gt.get("final_response") or "",
      "steps": normalize_steps(gt),
  }
