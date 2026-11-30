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

"""Sample store: upload, validate, persist, summarize task samples."""

import hashlib
import json
import os
from pathlib import Path
import re
import time
from typing import Any

from . import settings
from .task_schema import gold_tool_call_count
from .task_schema import normalize_task as normalize_task_schema

_CURRENT_DT_RE = re.compile(
    r"///\s*CURRENT\s+DATETIME\s*///\s*\n?\s*([0-9]{4}-[0-9]{2}-[0-9]{2}[T"
    r" ][0-9:.+\-]+)"
)
_SAMPLE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")


class SampleValidationError(ValueError):
  pass


def validate_sample(data: Any) -> None:
  """Reject anything that isn't a task JSON dict."""
  if not isinstance(data, dict):
    raise SampleValidationError("Sample must be a JSON object")
  if "environment_config" not in data:
    raise SampleValidationError("Missing environment_config")
  gts = data.get("gold_trajectories")
  if not isinstance(gts, list) or not gts:
    raise SampleValidationError("Missing gold_trajectories")
  steps = gts[0].get("steps")
  if not isinstance(steps, list) or not steps:
    raise SampleValidationError("gold_trajectories[0].steps missing or empty")
  known = {"text", "code", "thought", "function_call", "function_call_response"}
  first_kinds = {next(iter(s.keys()), None) for s in steps[:10]}
  if not first_kinds & known:
    raise SampleValidationError(
        "Steps are not in task JSON format (expected text/code/thought/"
        f"function_call keys, saw {sorted(k for k in first_kinds if k)})"
    )


def sample_id_for(data: dict, raw: bytes) -> str:
  sample_id = normalize_task_schema(data).get("task_id")
  if sample_id in (None, ""):
    sample_id = hashlib.sha256(raw).hexdigest()[:16]
  if not isinstance(sample_id, str) or not _SAMPLE_ID_RE.fullmatch(sample_id):
    raise SampleValidationError(
        "task_id must be 1-128 characters and contain only letters, numbers,"
        " dots, underscores, or hyphens"
    )
  if sample_id.endswith(".meta"):
    raise SampleValidationError("task_id cannot end with '.meta'")
  return sample_id


# --- Import normalization -----------------------------------------------------
# Two upload shapes are accepted besides the native single-task dict:
#  - a task set {"tasks": [task, ...]} (unwrapped, each task imported as its
#    own sample)
#  - LangChain-export gold trajectories: steps of {type: system|human|ai|tool,
#    data: {content, tool_calls, name, tool_call_id}}. They are converted to
#    the step format of the task JSON at import so everything downstream
#    (pairing, replay) sees one canonical format.


def _is_langchain_steps(steps: list) -> bool:
  return any(
      isinstance(s, dict) and "type" in s and "data" in s for s in steps[:5]
  )


def _lc_text(content: Any) -> str:
  if isinstance(content, str):
    return content
  if isinstance(content, list):
    parts = []
    for block in content:
      if isinstance(block, dict):
        parts.append(block.get("text") or block.get("thinking") or "")
      else:
        parts.append(str(block))
    return "".join(parts)
  return ""


def _convert_langchain_steps(steps: list) -> list[dict]:
  out: list[dict] = []
  for s in steps:
    if not isinstance(s, dict) or "data" not in s:
      continue  # e.g. trailing metrics record ({time_taken, ...})
    kind, data = s.get("type"), s.get("data") or {}
    if kind in ("system", "human"):
      content = _lc_text(data.get("content"))
      if content.strip():
        role = "SYSTEM" if kind == "system" else "USER"
        out.append({"text": {"content": content, "role": role}})
    elif kind == "ai":
      content = data.get("content")
      if isinstance(content, str) and content.strip():
        out.append({"text": {"content": content, "role": "AGENT"}})
      elif isinstance(content, list):
        for block in content:
          if not isinstance(block, dict):
            continue
          if (
              block.get("type") == "thinking"
              and (block.get("thinking") or "").strip()
          ):
            out.append(
                {"thought": {"content": block["thinking"], "role": "AGENT"}}
            )
          elif (
              block.get("type") == "text" and (block.get("text") or "").strip()
          ):
            out.append({"text": {"content": block["text"], "role": "AGENT"}})
      for tc in data.get("tool_calls") or []:
        out.append({
            "function_call": {
                "name": tc.get("name") or "",
                "arguments": tc.get("args") or {},
            }
        })
    elif kind == "tool":
      out.append({
          "function_call_response": {
              "name": data.get("name") or "",
              "arguments": {"result": data.get("content")},
          }
      })
  return out


def normalize_task(task: dict) -> dict:
  if not isinstance(task, dict):
    return task
  try:
    task = normalize_task_schema(task)
  except ValueError as error:
    raise SampleValidationError(str(error)) from error
  for gt in task.get("gold_trajectories") or []:
    steps = gt.get("steps") or []
    if _is_langchain_steps(steps):
      gt["steps"] = _convert_langchain_steps(steps)
  return task


def sample_path(sample_id: str) -> Path:
  if not isinstance(sample_id, str) or not _SAMPLE_ID_RE.fullmatch(sample_id):
    raise SampleValidationError("Invalid sample ID")
  if sample_id.endswith(".meta"):
    raise SampleValidationError("Invalid sample ID")
  return settings.SAMPLES_DIR / f"{sample_id}.json"


def _write_private(path: Path, data: bytes) -> None:
  descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode=0o600)
  with os.fdopen(descriptor, "wb") as output:
    output.write(data)
  path.chmod(0o600)


def save_sample(raw: bytes) -> dict:
  data = json.loads(raw)
  if isinstance(data, dict) and isinstance(data.get("tasks"), list):
    tasks = data["tasks"]
    if not tasks:
      raise SampleValidationError("Task set has an empty 'tasks' list")
  else:
    tasks = [data]

  normalized: list[dict] = []
  for i, task in enumerate(tasks):
    task = normalize_task(task)
    try:
      validate_sample(task)
    except SampleValidationError as e:
      prefix = f"tasks[{i}]: " if len(tasks) > 1 else ""
      raise SampleValidationError(f"{prefix}{e}") from e
    normalized.append(task)

  # Resolve and validate every ID before writing anything. A bad ID in the
  # second task must not leave the first task partially imported.
  prepared: list[tuple[dict, bytes, str]] = []
  seen_ids: set[str] = set()
  for task in normalized:
    task_bytes = json.dumps(task, indent=1).encode()
    sid = sample_id_for(task, task_bytes)
    if sid in seen_ids:
      raise SampleValidationError(f"Duplicate task_id in task set: {sid!r}")
    seen_ids.add(sid)
    prepared.append((task, task_bytes, sid))

  summaries = []
  for task, task_bytes, sid in prepared:
    _write_private(sample_path(sid), task_bytes)
    meta_path = settings.SAMPLES_DIR / f"{sid}.meta.json"
    _write_private(meta_path, json.dumps({"uploaded_at": time.time()}).encode())
    summaries.append(summarize(sid, task))

  first = dict(summaries[0])
  if len(summaries) > 1:
    first["imported_count"] = len(summaries)
  return first


def load(sample_id: str) -> dict:
  path = sample_path(sample_id)
  if not path.is_file():
    raise FileNotFoundError(f"Unknown sample {sample_id!r}")
  return normalize_task(json.loads(path.read_text()))


def extract_current_time(data: dict) -> str | None:
  gcv = (data.get("user_simulation_metadata") or {}).get(
      "global_context_variables"
  )
  if isinstance(gcv, str):
    m = _CURRENT_DT_RE.search(gcv)
    if m:
      return m.group(1).strip()
  return None


def services_of(data: dict) -> list[str]:
  data = normalize_task_schema(data)
  tools = (data.get("environment_config") or {}).get("available_services", [])
  return [t["connector"].lower() for t in tools if t.get("connector")]


def summarize(sample_id: str, data: dict | None = None) -> dict:
  data = normalize_task(data) if data is not None else load(sample_id)
  gts = data.get("gold_trajectories") or [{}]
  steps = gts[0].get("steps", [])
  kinds: dict[str, int] = {}
  for s in steps:
    k = next(iter(s.keys()), "unknown")
    kinds[k] = kinds.get(k, 0) + 1
  usm = data.get("user_simulation_metadata") or {}
  vcfs = data.get("verification") or {}
  meta_path = settings.SAMPLES_DIR / f"{sample_id}.meta.json"
  uploaded_at = None
  dataset = None
  if meta_path.is_file():
    metadata = json.loads(meta_path.read_text())
    uploaded_at = metadata.get("uploaded_at")
    source = metadata.get("dataset", metadata)
    if source.get("split") and source.get("setting"):
      dataset = {
          key: source.get(key)
          for key in (
              "setting",
              "split",
              "revision",
              "source_url",
              "dataset_order",
          )
      }
  return {
      "id": sample_id,
      "task_id": data.get("task_id"),
      "query": usm.get("query") or "",
      "services": services_of(data),
      "step_count": len(steps),
      "step_kinds": kinds,
      "tool_call_count": gold_tool_call_count(gts[0]),
      "gold_trajectory_count": len(data.get("gold_trajectories") or []),
      "current_time": extract_current_time(data),
      "has_reference_diff": bool(vcfs.get("gold_db_diff")),
      "task_name": (data.get("task_properties") or {}).get("task_name"),
      "uploaded_at": uploaded_at,
      **({"dataset": dataset} if dataset else {}),
  }


def list_samples() -> list[dict]:
  out = []
  for p in sorted(settings.SAMPLES_DIR.glob("*.json")):
    if p.name.endswith(".meta.json"):
      continue
    sid = p.stem
    try:
      out.append(summarize(sid))
    except Exception:  # noqa: BLE001 - skip corrupt files, keep the list up
      continue
  out.sort(
      key=lambda s: (
          0 if s.get("dataset") else 1,
          (s.get("dataset") or {}).get("dataset_order", 0),
          -(s.get("uploaded_at") or 0),
      )
  )
  return out
