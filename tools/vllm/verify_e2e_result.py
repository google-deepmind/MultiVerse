#!/usr/bin/env python3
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

"""Check the real tool cycle in results made with create_e2e_sample.py."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from uuid import UUID

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from multiverse.verification.scoring import validate_scoring_stamp
from tools.vllm.create_e2e_sample import CONTENT
from tools.vllm.create_e2e_sample import TITLE


def verify_result(data: dict) -> dict:
  # Infrastructure failures publish explicit null database/log fields. Keep
  # them in the report as failures instead of crashing the acceptance check.
  initial = (data.get("initial_db_state") or {}).get("notes_and_lists") or {}
  final = (data.get("final_db_state") or {}).get("notes_and_lists") or {}
  notes = final.get("notes") or {}
  note = next(iter(notes.values()), {}) if len(notes) == 1 else {}
  note_id = note.get("id", "")
  try:
    generated_uuid = UUID(note_id).version == 4
  except (ValueError, AttributeError, TypeError):
    generated_uuid = False

  logs = data.get("model_logs") or []
  calls = {
      call.get("id")
      for entry in logs
      if entry.get("type") == "ai"
      for call in entry.get("data", {}).get("tool_calls", [])
      if isinstance(call.get("id"), str) and call["id"]
  }
  result_indices = [
      index
      for index, entry in enumerate(logs)
      if entry.get("type") == "tool"
      and entry.get("data", {}).get("tool_call_id") in calls
      and note_id
      and note_id in str(entry.get("data", {}).get("content", ""))
  ]
  continuation = any(
      entry.get("type") == "ai"
      and note_id
      and note_id in str(entry.get("data", {}).get("content", ""))
      for index, entry in enumerate(logs)
      if result_indices and index > result_indices[-1]
  )
  scoring_valid, scoring_reason = validate_scoring_stamp(data)
  checks = {
      "fresh_notes_database": initial.get("notes") == {},
      "one_correct_note": (
          len(notes) == 1
          and note.get("title") == TITLE
          and note.get("content") == CONTENT
      ),
      "generated_uuid": generated_uuid,
      "tool_result_contains_uuid": bool(result_indices),
      "model_continued_after_tool_result": continuation,
      "final_answer_contains_uuid": (
          bool(note_id) and note_id in str(data.get("final_response_text", ""))
      ),
      "normal_completion": data.get("termination_reason") == "completed",
      "database_assertion_passed": data.get("final_assertion_outcome") is True,
      "scoring_completed": scoring_valid,
  }
  return {
      "passed": all(checks.values()),
      "checks": checks,
      "note_id": note_id,
      "scoring_reason": scoring_reason,
      "llm_database_grade": data.get("verifier_dblevel_outcome"),
      "action_model_calls": data.get("number_of_model_calls"),
      "tool_calls": data.get("number_of_tool_calls"),
  }


def main() -> None:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("results", type=Path, nargs="+")
  parser.add_argument("--output", type=Path)
  args = parser.parse_args()
  reports = []
  for path in args.results:
    paths = (
        sorted(path.rglob("00000_vllm-e2e-create-note.*.json"))
        if path.is_dir()
        else [path]
    )
    if not paths:
      reports.append(
          {"path": str(path), "passed": False, "error": "No task result"}
      )
    for result in paths:
      reports.append(
          {"path": str(result), **verify_result(json.loads(result.read_text()))}
      )
  rendered = json.dumps(reports, indent=2) + "\n"
  if args.output:
    args.output.write_text(rendered, encoding="utf-8")
  print(rendered, end="")
  sys.exit(0 if reports and all(report["passed"] for report in reports) else 1)


if __name__ == "__main__":
  main()
