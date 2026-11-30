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

"""DB state diffing: record-level computed diff + reference-diff parsing.

Computed diff granularity matches the gold_db_diff format:
entries of {path: [service, collection, record_id], op, old, new}. Deeper
structural detail is left to the frontend, which renders old/new side by side.
Collections that aren't dicts (lists, scalars) are compared whole at
[service, collection] granularity.
"""

import json
from typing import Any

from .task_schema import normalize_task

MISSING = "<MISSING>"


def _diff_level(path: list[str], old: Any, new: Any, out: list[dict]) -> None:
  if isinstance(old, dict) and isinstance(new, dict):
    for key in sorted(set(old) | set(new), key=str):
      sub_old = old.get(key, MISSING) if key in old else MISSING
      sub_new = new.get(key, MISSING) if key in new else MISSING
      if sub_old is MISSING:
        out.append({
            "path": path + [str(key)],
            "op": "added",
            "old": None,
            "new": sub_new,
        })
      elif sub_new is MISSING:
        out.append({
            "path": path + [str(key)],
            "op": "removed",
            "old": sub_old,
            "new": None,
        })
      elif sub_old != sub_new:
        # Record level (depth 2) is the reporting floor; above it, recurse.
        if len(path) < 2 and (
            isinstance(sub_old, dict) and isinstance(sub_new, dict)
        ):
          _diff_level(path + [str(key)], sub_old, sub_new, out)
        else:
          out.append({
              "path": path + [str(key)],
              "op": "changed",
              "old": sub_old,
              "new": sub_new,
          })
  elif old != new:
    out.append({"path": path, "op": "changed", "old": old, "new": new})


def compute_db_diff(
    initial: dict[str, Any], final: dict[str, Any]
) -> list[dict]:
  """Record-level diff entries between two {service: state} snapshots."""
  out: list[dict] = []
  _diff_level([], initial or {}, final or {}, out)
  return out


def parse_reference_diff(sample: dict) -> list[dict] | None:
  """verification.gold_db_diff -> entries.

  The field is a JSON *string* of [{path: [svc, coll, id], d1_content,
  d2_content}]; normalized to the computed-diff entry shape.
  """
  sample = normalize_task(sample)
  raw = (sample.get("verification") or {}).get("gold_db_diff")
  if not raw:
    return None
  try:
    entries = json.loads(raw) if isinstance(raw, str) else raw
  except ValueError:
    return None
  if not isinstance(entries, list):
    return None
  out = []
  for e in entries:
    if not isinstance(e, dict):
      continue
    d1, d2 = e.get("d1_content"), e.get("d2_content")
    d1_missing = isinstance(d1, str) and d1.startswith("<MISSING")
    d2_missing = isinstance(d2, str) and d2.startswith("<MISSING")
    op = "added" if d1_missing else "removed" if d2_missing else "changed"
    out.append({
        "path": [str(p) for p in e.get("path") or []],
        "op": op,
        "old": None if d1_missing else _maybe_parse(d1),
        "new": None if d2_missing else _maybe_parse(d2),
    })
  return out


def _maybe_parse(value: Any) -> Any:
  """Reference diff content is sometimes a repr/JSON string; try to lift it."""
  if not isinstance(value, str):
    return value
  import ast

  for parser in (json.loads, ast.literal_eval):
    try:
      return parser(value)
    except (ValueError, SyntaxError):
      continue
  return value


def apply_reference_diff(
    initial: dict[str, Any], entries: list[dict]
) -> dict[str, Any]:
  """Best-effort final state: apply path-addressed entries onto a copy."""
  state = json.loads(json.dumps(initial))
  for e in entries:
    path = e.get("path") or []
    if not path:
      continue
    node = state
    for seg in path[:-1]:
      if not isinstance(node, dict):
        node = None
        break
      node = node.setdefault(seg, {})
    if not isinstance(node, dict):
      continue
    leaf = path[-1]
    if e["op"] == "removed":
      node.pop(leaf, None)
    else:
      node[leaf] = e.get("new")
  return state
