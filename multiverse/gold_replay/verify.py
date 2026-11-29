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

"""Optional native judging of a gold replay; inspection makes no model calls.

This command consumes the replay's saved native messages unchanged. It does
not rewrite roles, instructions, DB aliases, expected outcomes, or gold steps.
"""

from __future__ import annotations

import argparse
import copy
import gzip
import hashlib
import json
from pathlib import Path


def load_inputs(path):
  raw = path.read_bytes()
  payload = json.loads(gzip.decompress(raw) if path.suffix == ".gz" else raw)
  if not isinstance(payload, dict):
    raise ValueError("Replay inputs must be an evaluation record")
  provenance = payload.get("gold_replay_provenance", {})
  if provenance.get("source_format") != "dataset_assistant_message_id":
    raise ValueError(
        "Expected native dataset replay output, not an audit override"
    )
  if provenance.get("score_eligible") is not True:
    raise ValueError("Replay did not produce complete, score-eligible evidence")
  if not isinstance(payload.get("trajectory"), list):
    raise ValueError("Replay lacks native message history")
  return payload, hashlib.sha256(raw).hexdigest()


def joint_verdict(payload, dimensions):
  """Return None for unresolved evidence; never treat missing scores as pass."""
  values = [payload.get("final_assertion_verdict")]
  values += [payload.get(f"verifier_{dim}_verdict") for dim in dimensions]
  if any(type(value) is not bool for value in values):
    return None
  return all(values)


def main(argv=None):
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--input", type=Path, required=True)
  parser.add_argument("--output", type=Path)
  parser.add_argument("--verifier_model", default="gemini_3_1_pro_high")
  parser.add_argument(
      "--execute",
      action="store_true",
      help="Call the native LLM judges; otherwise inspect only",
  )
  args = parser.parse_args(argv)
  from multiverse.verification import scoring

  payload, digest = load_inputs(args.input)
  dimensions = scoring.expected_verifier_dimensions(payload)
  summary = {
      "sample_id": payload.get("sample_id"),
      "executed": False,
      "dimensions": dimensions,
      "votes": scoring.NUMBER_OF_VERIFIER_VOTES,
      "verifier_model": args.verifier_model,
      "planned_judge_calls_without_retries": (
          len(dimensions) * scoring.NUMBER_OF_VERIFIER_VOTES
      ),
  }
  if not args.execute:
    print(json.dumps(summary, sort_keys=True))
    return 0
  if args.output is None:
    parser.error("--execute requires a new --output path")
  output = args.output.resolve()
  if output == args.input.resolve() or output.exists():
    parser.error(
        "Output must be a new file; replay inputs cannot be overwritten"
    )
  dataset_dir = payload["gold_replay_provenance"].get("dataset_directory")
  if dataset_dir and output.is_relative_to(Path(dataset_dir).resolve()):
    parser.error("Judge output must be outside the dataset directory")
  if not output.parent.is_dir():
    parser.error("Output parent directory does not exist")
  before = copy.deepcopy(payload)
  result = scoring.verify_prepared_result(
      payload,
      payload["model_name"],
      args.verifier_model,
      agent_type="bare_harness_agent",
      votes=scoring.NUMBER_OF_VERIFIER_VOTES,
  )
  if payload != before:
    raise RuntimeError("Native scorer mutated its input record")
  if hashlib.sha256(args.input.read_bytes()).hexdigest() != digest:
    raise RuntimeError("Replay inputs changed during verification")
  if result.complete:
    valid, reason = scoring.validate_scoring_stamp(
        result.payload,
        declared_number_of_verifier_votes=scoring.NUMBER_OF_VERIFIER_VOTES,
        expected_verifier_model=args.verifier_model,
    )
    if not valid:
      raise RuntimeError(f"Native scoring record is invalid: {reason}")
  outcome = (
      joint_verdict(result.payload, dimensions) if result.complete else None
  )
  summary.update(
      executed=True,
      complete=result.complete,
      joint_verdict=outcome,
      source_sha256=digest,
  )
  result.payload["gold_verification"] = summary
  raw = (
      json.dumps(
          result.payload, ensure_ascii=False, sort_keys=True, default=str
      )
      + "\n"
  ).encode()
  with output.open("xb") as stream:
    stream.write(gzip.compress(raw, mtime=0) if output.suffix == ".gz" else raw)
  print(json.dumps(summary, sort_keys=True))
  return 0 if outcome is True else 1 if outcome is False else 2


if __name__ == "__main__":
  raise SystemExit(main())
