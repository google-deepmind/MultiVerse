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

"""Inspect or replay one gold trajectory directly from a task dataset.

Inspection is the default and makes no API or model calls. Execution requires
--execute in a fresh official /content evaluation container. Replay output is
written outside the dataset directory. Native judge calls are a separate step.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
import copy
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import traceback
from typing import Any

from multiverse_cli.release import api_content_path
from multiverse_cli.release import get_api_version
from multiverse_cli.release import normalize_api_version
from multiverse_cli.release import validate_image_api_identity

from multiverse.schema.task_schema import normalize_task


def parse_api_version(value: str) -> str:
  """Validate either public API release, accepting an optional V/v prefix."""
  try:
    return normalize_api_version(value)
  except ValueError as error:
    raise argparse.ArgumentTypeError(str(error)) from error


def read_api_identity(
    api_version: str | None = None,
    environment: Mapping[str, str] | None = None,
) -> dict[str, str]:
  """Read the API release and archive path configured in the image."""
  identity = validate_image_api_identity(
      api_version,
      image_environment=os.environ if environment is None else environment,
  )
  return {
      "api_version": identity["api_version"],
      "api_content_tar": identity["content_tar"],
  }


def write_json(path: Path, value: Any) -> None:
  opener = gzip.open if path.suffix == ".gz" else open
  with opener(path, "wt", encoding="utf-8") as handle:
    json.dump(value, handle, ensure_ascii=False, sort_keys=True, default=str)
    handle.write("\n")


def exception_record(error: BaseException, phase: str) -> dict[str, Any]:
  return {
      "phase": phase,
      "error_kind": getattr(error, "error_kind", type(error).__name__),
      "exception_type": type(error).__name__,
      "message": str(error) or repr(error),
      "traceback": traceback.format_exc(),
  }


def project_trace(
    steps: list[dict], live_batches: list[list[dict]]
) -> tuple[list[dict], dict]:
  """Construct native messages once from gold steps and actual call results.

  Only explicit assistant_message_id fields combine text and calls. Contiguous
  calls without one remain one batch. Tool results come only from execution;
  neither expected responses nor caller-supplied overrides fill missing data.
  """
  from multiverse.utils.gold_messages import gold_message_groups

  groups = gold_message_groups(steps)
  starts = {indices[0]: (mid, indices) for mid, indices in groups.items()}
  expected_batches = []
  cursor = 0
  while cursor < len(steps):
    if "function_call" not in steps[cursor]:
      cursor += 1
      continue
    expected = []
    while cursor < len(steps) and "function_call" in steps[cursor]:
      expected.append(cursor)
      cursor += 1
    expected_batches.append(expected)
  if len(live_batches) > len(expected_batches):
    raise ValueError(
        "Live trace has more call batches than the gold trajectory"
    )
  batch_complete = []
  for bindex, live in enumerate(live_batches):
    expected = expected_batches[bindex]
    if not isinstance(live, list) or len(live) > len(expected):
      raise ValueError(f"Live batch {bindex} has an invalid call count")
    for cindex, item in enumerate(live):
      name = steps[expected[cindex]]["function_call"]["name"]
      if (
          item.get("name") != name
          or item.get("id") != f"gold_{bindex}_{cindex}"
      ):
        raise ValueError(
            f"Live call {bindex}.{cindex} does not match the gold call"
        )
      if "result" in item:
        if not isinstance(item.get("arguments"), dict):
          raise ValueError(
              f"Live call {bindex}.{cindex} has no executed arguments"
          )
      elif "exception" not in item:
        raise ValueError(
            f"Live call {bindex}.{cindex} has neither result nor exception"
        )
      if "exception" in item and cindex != len(live) - 1:
        raise ValueError(
            f"Live batch {bindex} continues after an interrupted call"
        )
    complete = len(live) == len(expected) and all(
        "result" in item and "exception" not in item for item in live
    )
    if not complete and bindex != len(live_batches) - 1:
      raise ValueError(f"Live trace continues after incomplete batch {bindex}")
    batch_complete.append(complete)
  replay_complete = len(live_batches) == len(expected_batches) and all(
      batch_complete
  )
  messages = []
  final_text = final_step = None
  unspecified = []
  batch_index = index = 0
  conversation_started = False
  while index < len(steps):
    step = steps[index]
    if "text" in step and index not in starts:
      text = step["text"]
      role = text.get("role", "UNSPECIFIED_ROLE")
      if role == "AGENT":
        kind = "ai"
      elif role == "USER":
        kind = "human"
      else:
        # The native gold format uses a leading unspecified text as
        # system context and later unspecified text as annotator input.
        # Preserve the authored bytes: do not prepend instructions.
        kind = "human" if conversation_started else "system"
        unspecified.append(index)
      messages.append({
          "type": kind,
          "data": {"content": text.get("content", ""), "tool_calls": []},
          "gold_step_index": index,
          "gold_source_role": role,
      })
      if role == "AGENT" and text.get("content", "").strip():
        final_text, final_step = text["content"], index
      conversation_started = conversation_started or kind != "system"
      index += 1
    elif "thought" in step:
      # Source thoughts remain in evidence.gold_steps. They are not
      # extra visible assistant messages or added judge instructions.
      conversation_started = True
      index += 1
    elif "function_call" in step or index in starts:
      first = index
      content = ""
      message_id = None
      if index in starts:
        message_id, indices = starts[index]
        content = step["text"]["content"]
        index += 1
      call_start = index
      while index < len(steps) and "function_call" in steps[index]:
        index += 1
      call_end = index
      while index < len(steps) and "function_call_response" in steps[index]:
        index += 1
      live = (
          live_batches[batch_index] if batch_index < len(live_batches) else []
      )
      completed = [item for item in live if "result" in item]
      complete = (
          batch_index < len(batch_complete) and batch_complete[batch_index]
      )
      if completed:
        message = {
            "type": "ai",
            "data": {
                "content": content,
                "tool_calls": [
                    {
                        "name": item["name"],
                        "args": item["arguments"],
                        "id": item["id"],
                    }
                    for item in completed
                ],
            },
            "gold_step_index": first,
            "gold_batch_index": batch_index,
        }
        if message_id is not None:
          message["assistant_message_id"] = message_id
          message["gold_step_indices"] = [
              first,
              *range(call_start, call_start + len(completed)),
          ]
        if not complete:
          message["gold_partial_batch"] = True
        messages.append(message)
        if content.strip():
          final_text, final_step = content, first
        for item in completed:
          messages.append({
              "type": "tool",
              "data": {
                  "content": str(item["result"]),
                  "tool_call_id": item["id"],
                  "name": item["name"],
              },
              "gold_batch_index": batch_index,
          })
      conversation_started = True
      batch_index += 1
      if not complete:
        # Do not project later source text, including its success
        # claim, when execution stopped before reaching those steps.
        break
    else:
      # Structural validation rejects code-only/orphan responses before
      # any connector is called; retain failure evidence if interrupted.
      index += 1
  if not replay_complete:
    final_text = final_step = None
  return messages, {
      "final_response_text": final_text,
      "final_response_source": (
          "last_nonempty_AGENT_text" if final_step is not None else "absent"
      ),
      "final_response_step_index": final_step,
      "unspecified_role_step_indices": unspecified,
      "assistant_message_groups": groups,
      "projection_complete": replay_complete,
      "assistant_text_policy": "verbatim dataset text; no substitutions",
      "batch_policy": (
          "explicit text/call messages; ungrouped contiguous call batches"
      ),
      "thought_policy": "source evidence only, not visible assistant turns",
  }


def replay_task(
    sample: dict, args: argparse.Namespace, output_dir: Path
) -> dict:
  api_identity = read_api_identity(
      getattr(args, "api_version", None),
  )
  # Import order matches the existing oracle: worker installs auth/freezegun
  # patches before task setup freezes the simulation clock.
  from multiverse.config import CONTENT_DIR
  import multiverse.execution.worker  # noqa: F401

  if (
      CONTENT_DIR.resolve() != Path("/content")
      or not Path("/.dockerenv").is_file()
  ):
    raise RuntimeError(
        "Gold execution requires a fresh official /content Docker container"
    )
  from multiverse.execution.engine import EvaluationConfig
  from multiverse.execution.engine import EvaluationOrchestrator
  from multiverse.execution.evaluation_state import evaluation_data
  from multiverse.execution.task_runtime import prepare_task_runtime
  from multiverse.gold_replay import engine as gold
  from multiverse.results.inference_identity import sample_input_digests_from_object
  from multiverse.utils.deadline import monotonic_now
  from multiverse.utils.exception_log import configure as configure_exception_log
  from multiverse.utils.notebook_utils import execute_assertion_code
  from multiverse.verification.result_preparation import prepare_inference_inputs

  configure_exception_log(str(output_dir / "exceptions.jsonl"))
  started = monotonic_now()
  phase = "metadata"
  record = {
      "sample_id": sample.get("sample_id"),
      "task_id": sample.get("task_id"),
      "family": args.family,
      **api_identity,
      "verdict": "ERROR",
      "error_kind": "oracle_incomplete",
      "message": "",
      "exceptions": [],
      "final_assertion_outcome": None,
      "failing_line": None,
      "replay_complete": False,
      "replay_faithful": False,
      "score_eligible": False,
      "batches": 0,
      "calls": 0,
      "expected_batches": None,
      "expected_calls": None,
      "diverged_calls": [],
      "substitutions": [],
      "refused_bindings": [],
      "guard": None,
  }
  evidence = {
      "sample_id": sample.get("sample_id"),
      "gold_steps": [],
      "live_batches": [],
      "exceptions": record["exceptions"],
  }
  replayed = []
  runtime = None
  orchestrator = None
  ledger = None
  snapshots_ready = False
  try:
    gold_trajectories = sample.get("gold_trajectories") or []
    steps = gold_trajectories[0].get("steps", []) if gold_trajectories else []
    evidence["gold_steps"] = steps
    from multiverse.utils.gold_messages import gold_message_groups

    gold_message_groups(steps)
    batches = gold.gold_call_batches(sample)
    record["replay_adapter_version"] = 2
    record["response_pairing"] = [
        {
            "batch_index": batch[0].batch_index,
            "method": batch[0].recorded_response_pairing_method,
            "source_response_indices": [
                call.recorded_response_source_index for call in batch
            ],
            "call_names": [call.name for call in batch],
        }
        for batch in batches
    ]
    record["expected_batches"] = len(batches)
    record["expected_calls"] = sum(map(len, batches))
    phase = "setup"
    runtime = prepare_task_runtime(
        sample,
        args.action_model,
        args.user_simulator_model,
        agent_type="gold_replay",
    )
    orchestrator = EvaluationOrchestrator(
        EvaluationConfig(args.action_model, "gold_replay"),
        sample,
        args.user_simulator_model,
    )
    orchestrator._evaluation_modules = tuple(runtime.modules)
    evaluation_data["sample_id"] = sample.get("sample_id")
    evaluation_data["final_db_state"] = None
    phase = "initial_snapshot"
    evaluation_data["initial_db_state"] = copy.deepcopy(
        orchestrator._capture_db_state(runtime.modules, "initial")
    )
    ledger = gold.armed_ledger(evaluation_data["initial_db_state"])
    phase = "replay_preflight"
    gold.verify_gold_execution_environment(batches, runtime.modules)
    phase = "replay"
    for batch in batches:
      results = []
      live = []
      replayed.append(results)
      evidence["live_batches"].append(live)
      for call in batch:
        item = {
            "id": call.tool_call_id,
            "name": call.name,
            "batch_index": call.batch_index,
            "call_index": call.call_index,
            "recorded_arguments": call.arguments,
            "recorded_response": call.recorded_response,
            "recorded_response_name": call.recorded_response_name,
            "recorded_response_source_index": (
                call.recorded_response_source_index
            ),
            "recorded_response_pairing_method": (
                call.recorded_response_pairing_method
            ),
        }
        live.append(item)
        try:
          # One call at a time retains partial evidence if a typed
          # exception interrupts a batch. The projection preserves
          # the original batch grouping.
          result = gold.replay_gold_batch([call], runtime.modules, ledger)[0]
        except BaseException as error:
          if hasattr(error, "replay_live_result"):
            item["result"] = error.replay_live_result
            item["arguments"] = error.replay_live_arguments
            record["calls"] += 1
          item["exception"] = exception_record(error, phase)
          raise
        results.append(result)
        import dataclasses

        item.update({
            "arguments": result.arguments,
            "result": result.result,
            "substitutions": [
                dataclasses.asdict(x) for x in result.substitutions
            ],
            "refused_bindings": [
                dataclasses.asdict(x) for x in result.refused_bindings
            ],
            "divergence": (
                dataclasses.asdict(result.divergence)
                if result.divergence
                else None
            ),
        })
        record["calls"] += 1
      record["batches"] += 1
    record["replay_complete"] = True
    phase = "final_snapshot"
    orchestrator._freeze_final_db_state(evaluation_data)
    snapshots_ready = True
    phase = "faithfulness"
    try:
      gold.assert_replay_faithful(replayed)
      record["replay_faithful"] = True
    except Exception as error:
      record["exceptions"].append(exception_record(error, phase))
      record.update(
          error_kind=getattr(error, "error_kind", type(error).__name__),
          message=str(error),
      )
    # Even a divergent replay gets a separately labelled assertion
    # diagnostic. It can never receive PASS or eligible LLM scoring.
    phase = "final_assertion"
    if not runtime.final_assertion_cells:
      record.update(
          error_kind="no_final_assertion_cell",
          message="task carries no deterministic final assertion",
      )
    else:
      passed, message, failing_line = execute_assertion_code(
          runtime.final_assertion_cells, raise_program_errors=True
      )
      record.update(
          assertion_helper_outcome=bool(passed),
          failing_line=failing_line,
          final_assertion_message=str(message or ""),
          final_assertion_outcome=bool(passed),
      )
      if record["replay_faithful"]:
        record.update(
            verdict="PASS" if passed else "FAIL",
            error_kind=None,
            message=str(message or ""),
        )
  except BaseException as error:
    record["exceptions"].append(exception_record(error, phase))
    record.update(
        verdict="ERROR",
        error_kind=getattr(error, "error_kind", type(error).__name__),
        message=str(error) or repr(error),
    )
    if (
        orchestrator is not None
        and evaluation_data.get("initial_db_state") is not None
    ):
      try:
        orchestrator._freeze_final_db_state(evaluation_data)
        snapshots_ready = evaluation_data.get("final_db_state") is not None
      except BaseException as snapshot_error:
        record["exceptions"].append(
            exception_record(snapshot_error, "final_snapshot_after_error")
        )
  finally:
    record["typed_identifier_bindings"] = (
        ledger.typed_binding_records if ledger else []
    )
    record["substitutions"] = gold.substitution_records(replayed)
    record["refused_bindings"] = gold.refused_binding_records(replayed)
    record["guard"] = (
        gold.replay_guard_record(replayed)
        if any(replayed)
        else (
            {
                "armed": ledger.guard_armed,
                "protected_value_count": len(ledger.protected_values),
            }
            if ledger
            else None
        )
    )
    record["diverged_calls"] = [
        {
            "id": item.call.tool_call_id,
            "name": item.call.name,
            "kind": item.divergence.kind,
            "detail": item.divergence.detail,
        }
        for item in gold.divergent_results(replayed)
        if item.divergence is not None
    ]
    try:
      messages, trace_info = project_trace(
          evidence["gold_steps"], evidence["live_batches"]
      )
    except Exception as error:
      record["exceptions"].append(exception_record(error, "trace_projection"))
      messages = []
      trace_info = {"projection_complete": False, "final_response_text": None}
      if record["verdict"] != "ERROR":
        record.update(
            verdict="ERROR", error_kind="gold_trace_invalid", message=str(error)
        )
    record["trace_reconstruction"] = trace_info
    text_identifier_warnings = []
    if ledger:
      for index, step in enumerate(evidence["gold_steps"]):
        value = step.get("text", {})
        if value.get("role") != "AGENT":
          continue
        for old, new in ledger.bindings.items():
          if str(old) in value.get("content", ""):
            text_identifier_warnings.append({
                "step_index": index,
                "recorded_identifier": old,
                "live_identifier": new,
            })
    record["text_identifier_warnings"] = text_identifier_warnings
    # A deterministic assertion program error does not invalidate the
    # pre-assertion final DB: the independent raters can still evaluate it.
    record["score_eligible"] = bool(
        record["replay_complete"]
        and record["replay_faithful"]
        and snapshots_ready
        and trace_info.get("projection_complete")
    )
    record["seconds"] = round(monotonic_now() - started, 3)
    if snapshots_ready:
      try:
        _, scoring_digest = sample_input_digests_from_object(sample)
        canonical_source = json.dumps(
            sample, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
        evaluation_data.update({
            "trajectory": messages,
            "final_response_text": trace_info["final_response_text"],
            "final_assertion_outcome": record["final_assertion_outcome"],
            "final_assertion_errors": record.get("final_assertion_message"),
            "assertion_failing_line": record["failing_line"],
            "model_name": args.action_model,
            "agent": "gold_replay",
            **api_identity,
            "number_of_tool_calls": record["calls"],
            "number_of_model_calls": 0,
            "user_simulator_model": args.user_simulator_model,
            "gold_replay_provenance": {
                "source_format": "dataset_assistant_message_id",
                **api_identity,
                "dataset_directory": str(dataset_root(args.input)),
                "typed_identifier_bindings": (
                    ledger.typed_binding_records if ledger else []
                ),
                "score_eligible": record["score_eligible"],
                "replay_faithful": record["replay_faithful"],
                "sample_scoring_sha256": scoring_digest,
                "source_task_canonical_sha256": (
                    hashlib.sha256(canonical_source).hexdigest()
                ),
                "trace_reconstruction": trace_info,
                "text_identifier_warnings": text_identifier_warnings,
                "replay_adapter_version": 2,
                "response_pairing": record.get("response_pairing", []),
                "limitation": (
                    "Gold observations use matching positional names or a"
                    " proved unique name permutation; successful structured"
                    " contents are not fully compared; batches execute"
                    " sequentially."
                ),
            },
        })
        prepare_inference_inputs(evaluation_data)
        # prepare_inference_inputs may read a terminal metadata item;
        # this standalone trace has an explicit assertion owner.
        evaluation_data["final_assertion_outcome"] = record[
            "final_assertion_outcome"
        ]
        evaluation_data["final_assertion_errors"] = record.get(
            "final_assertion_message"
        )
        write_json(output_dir / "score_inputs.json.gz", evaluation_data)
        record["score_inputs_file"] = "score_inputs.json.gz"
      except BaseException as error:
        record["exceptions"].append(
            exception_record(error, "save_scoring_inputs")
        )
        record["score_eligible"] = False
        record["scoring_input_error"] = str(error)
    evidence["record"] = record
    write_json(output_dir / "evidence.json.gz", evidence)
    write_json(output_dir / "result.json", record)
  return record


def load_task(input_path: Path, index: int) -> dict:
  """Read one task without materializing any per-task input files."""
  from multiverse.benchmark.tasks import parse_samples

  tasks = parse_samples(str(input_path))
  if not 0 <= index < len(tasks):
    raise ValueError(
        f"Task index {index} outside dataset of {len(tasks)} tasks"
    )
  sample = normalize_task(tasks[index])
  sample["sample_id"] = f"{index:05d}_{sample.get('task_id', '')}"
  return sample


def dataset_root(input_path: Path) -> Path:
  """The directory that holds the dataset: the file's, or the directory itself."""
  resolved = input_path.resolve()
  return resolved if resolved.is_dir() else resolved.parent


def validate_output_path(input_path: Path, output_path: Path) -> None:
  """Never mix replay output with the dataset or overwrite evidence."""
  if output_path.resolve().is_relative_to(dataset_root(input_path)):
    raise ValueError("Replay output must be outside the dataset directory")
  if output_path.exists():
    raise FileExistsError(f"Choose a new output directory: {output_path}")


def main(argv=None) -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument(
      "--input",
      required=True,
      type=Path,
      help=(
          "Local dataset of one setting: a Parquet task file or a directory"
          " of Parquet files"
      ),
  )
  parser.add_argument(
      "--index", required=True, type=int, help="zero-based task index"
  )
  parser.add_argument(
      "--family", choices=("ST", "IF", "MT", "MTIF"), required=True
  )
  parser.add_argument("--output_dir", type=Path)
  parser.add_argument(
      "--api_version",
      type=parse_api_version,
      default=None,
      help=(
          "API release: v1.0.0 or v1.1.0 (default: selected environment or"
          " v1.1.0)"
      ),
  )
  parser.add_argument(
      "--execute",
      action="store_true",
      help="Execute APIs and assertions; never calls LLM judges",
  )
  parser.add_argument(
      "--agent_model",
      dest="action_model",
      metavar="AGENT_MODEL",
      default="gemini_3_flash",
      help="Native schema/trace formatting identity; no agent model is invoked",
  )
  parser.add_argument("--user_simulator_model", default="gemini_3_1_pro_high")
  args = parser.parse_args(argv)
  args.api_version = get_api_version(args.api_version)
  if args.input.suffix != ".parquet" and not args.input.is_dir():
    parser.error("--input must be a task dataset, not a per-task override")
  if args.execute:
    if args.output_dir is None:
      parser.error("--execute requires a fresh --output_dir")
    try:
      read_api_identity(args.api_version)
    except ValueError as error:
      parser.error(str(error))
  sample = load_task(args.input.resolve(), args.index)
  from multiverse.gold_replay.engine import gold_call_batches
  from multiverse.utils.gold_messages import gold_message_groups

  steps = sample.get("gold_trajectories", [{}])[0].get("steps", [])
  groups = gold_message_groups(steps)
  batches = gold_call_batches(sample)
  if not args.execute:
    print(
        json.dumps(
            {
                "sample_id": sample["sample_id"],
                "executed": False,
                "requested_api_version": args.api_version,
                "calls": sum(map(len, batches)),
                "batches": len(batches),
                "assistant_message_groups": groups,
            },
            sort_keys=True,
        )
    )
    return 0
  output = args.output_dir.resolve()
  validate_output_path(args.input, output)
  from multiverse.config import CONTENT_DIR

  if (
      CONTENT_DIR.resolve() != Path("/content")
      or not Path("/.dockerenv").is_file()
  ):
    parser.error(
        "--execute must run in a fresh official /content evaluation container"
    )
  output.mkdir(parents=True, exist_ok=False)
  os.environ["MULTIVERSE_AGENT_FILE_ROOT"] = str(output / "agent_files")
  os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
  record = replay_task(sample, args, output)
  print(json.dumps(record, sort_keys=True, default=str), flush=True)
  return {"PASS": 0, "FAIL": 1}.get(record["verdict"], 2)


if __name__ == "__main__":
  raise SystemExit(main())
