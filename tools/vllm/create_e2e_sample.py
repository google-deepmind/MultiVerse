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

"""Create a small real benchmark task for vLLM harness integration checks.

The task uses the approved Notes and Lists API. Its returned UUID is generated
by the tool, so checking that UUID in the final answer verifies continuation
after a real tool result. No model-generated grade is needed to establish the
database assertion or the UUID check.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from multiverse.benchmark.tasks import write_tasks
from multiverse.verification.diff_calculator import DiffCalculator

SAMPLE_ID = "vllm-e2e-create-note"
TITLE = "vLLM end-to-end test"
CONTENT = "The local model called the Notes and Lists tool."


def reference_diff() -> str:
  """The reference UUID is an example; the live tool's ID is absent from the query."""
  note_id = "00000000-0000-4000-8000-000000000001"
  initial = dict(
      notes={}, lists={}, operation_log={}, title_index={}, content_index={}
  )
  note = dict(
      id=note_id,
      title=TITLE,
      content=CONTENT,
      content_history=[],
      created_at="2026-10-09T12:00:00Z",
      updated_at="2026-10-09T12:00:00Z",
  )
  final = {
      **initial,
      "notes": {note_id: note},
      "title_index": {TITLE: [note_id]},
      "content_index": {
          word: [note_id]
          for word in (
              "and",
              "called",
              "lists",
              "local",
              "model",
              "notes",
              "the",
              "tool",
          )
      },
  }
  return DiffCalculator.calculate_database_diff(
      {"notes_and_lists": initial},
      {"notes_and_lists": final},
  )


def sample_dict() -> dict:
  arguments = json.dumps(
      {"title": TITLE, "text_content": CONTENT}, separators=(",", ":")
  )
  command = (
      "curl -sS -X POST "
      "http://multiverse-rest-gate:8080/notes_and_lists/create_note "
      "-H 'Content-Type: application/json' -d '"
      + arguments
      + "'"
  )
  return {
      "task_id": SAMPLE_ID,
      "user_simulation_metadata": {
          "global_context_variables": (
              "/// CURRENT DATETIME ///\n2026-10-09T12:00:00Z"
          ),
          "query": (
              "Create exactly one note using Notes and Lists. If your available"
              " tools include exec, call exec with its command argument set to"
              " this shell command (keep the single quotes as shown):\n"
              + command
              + "\nOtherwise, call the available create_note tool with these"
              " arguments: "
              + arguments
              + ". After the tool returns, reply with only the new note's ID."
          ),
          "expected_outcome": (
              "Exactly one note exists with the requested title and content."
          ),
      },
      "environment_config": {
          "available_services": [{"connector": "NOTES_AND_LISTS"}],
          "initialization": {
              "setup_code": (
                  "from notes_and_lists.SimulationEngine.db import DB\n"
                  "DB.clear()\n"
                  "DB.update(notes={}, lists={}, operation_log={}, "
                  "title_index={}, content_index={})\n"
              ),
              "initial_time_utc": "2026-10-09T12:00:00Z",
          },
      },
      "verification": {
          "gold_db_diff": reference_diff(),
          "assertion_code": (
              "from notes_and_lists.SimulationEngine.db import DB\n"
              "assert len(DB['notes']) == 1, 'Expected exactly one real note'\n"
              "note = next(iter(DB['notes'].values()))\n"
              f"assert note['title'] == {TITLE!r}\n"
              f"assert note['content'] == {CONTENT!r}\n"
          ),
      },
  }


def main() -> None:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--output_dir", type=Path, required=True)
  args = parser.parse_args()
  args.output_dir.mkdir(parents=True, exist_ok=True)
  payload = sample_dict()
  write_tasks(str(args.output_dir / "vllm-e2e.parquet"), [payload])
  (args.output_dir / f"{SAMPLE_ID}.json").write_text(
      json.dumps(payload, indent=2) + "\n", encoding="utf-8"
  )
  print(f"Created {SAMPLE_ID} under {args.output_dir}")


if __name__ == "__main__":
  main()
