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

"""Worker process that runs one evaluation task."""

import argparse
import json
import os
import re
import sys
import traceback

# Gemini is AI Studio-only. Remove the google-genai SDK's ambient Vertex switch
# before importing any agent or provider module.
os.environ.pop("GOOGLE_GENAI_USE_VERTEXAI", None)

# Freeze gun fix for langchain-google-genai package
import freezegun
from multiverse_cli.release import DEFAULT_USER_SIMULATOR_MODEL
from multiverse_cli.release import DEFAULT_VERIFIER_MODEL
from multiverse_cli.release import get_api_version
from multiverse_cli.release import validate_image_api_identity

from multiverse.config import CONTENT_DIR
from multiverse.config import PROJECT_ROOT
# Import get_model_name from model_config
from multiverse.exceptions import DBInitializationError
from multiverse.exceptions import EvaluationDisposition
from multiverse.exceptions import EvaluationDispositionError
from multiverse.exceptions import HarnessSecurityError
from multiverse.exceptions import MaxToolLimitExceeded
from multiverse.exceptions import OtherError
from multiverse.exceptions import UnresolvedFailure
from multiverse.exceptions import UnscoredExecutionError
from multiverse.execution.engine import start_evaluation
from multiverse.execution.evaluation_state import evaluation_data
from multiverse.execution.record import ExecutionRecord
from multiverse.model_registry.model_config import canonical_model_dir_name
from multiverse.model_registry.model_config import validate_vllm_selection
from multiverse.model_registry.model_config import VLLM_PROFILE_ENV
from multiverse.results.paths import clean_sample_id
from multiverse.schema.task_schema import normalize_task
from multiverse.utils.exception_log import configure as configure_exception_log
from multiverse.utils.exception_log import EXCEPTION_LOG_FILENAME
from multiverse.utils.timing import timing
from multiverse.verification.result_preparation import save_inference_result

_real_freeze_time = freezegun.freeze_time

_DISPOSITION_EXIT_CODES = {
    "setup_infra": 70,
    "transient_infra": 71,
    "security_failure": 72,
}
_UNRESOLVED_EXECUTION_EXIT_CODE = 73


def patched_freeze_time(*args, **kwargs):
  ignore = set(kwargs.pop("ignore", []))
  # "subprocess" keeps process deadlines on real wall-clock time.
  #
  # Without the exemption, a deadline in `subprocess` mixes a frozen clock
  # read (epoch scale, ~1.77e9) with a real monotonic read (uptime scale,
  # ~1e7). The remaining time is then hugely negative, and
  # `communicate(timeout=...)` kills a healthy child at once while
  # TimeoutExpired reports the configured timeout, which looks like a hang.
  #
  # Freezegun matches `ignore` by module-name PREFIX.  "google." keeps the
  # external Google SDK modules on wall time.  The trailing dot is
  # significant: "google" would also match any simulated connector whose
  # package name merely starts with those letters and let its task
  # timestamps escape the simulation, while "google." matches only the
  # external namespace package.
  ignore.update([
      "subprocess",
      "google.",
      "grpc",
      "requests",
      "httpx",
      "aiohttp",
      "asyncio",
  ])
  return _real_freeze_time(*args, ignore=list(ignore), **kwargs)


# patch globally
freezegun.freeze_time = patched_freeze_time


def _describe_exception(e: BaseException) -> str:
  """Render an exception as its full cause/context chain plus a traceback tail.

  str(e) is empty for several exception types (notably the asyncio.TimeoutError
  that aiohttp raises from a cancelled request), which would otherwise record a
  blank error. Walking the __cause__/__context__ chain and appending the
  traceback preserves the real failure site.
  """
  chain = []
  seen = set()
  cur = e
  while cur is not None and id(cur) not in seen:
    seen.add(id(cur))
    msg = str(cur)
    chain.append(f"{type(cur).__name__}: {msg}" if msg else type(cur).__name__)
    cur = cur.__cause__ or cur.__context__
  tb = "".join(traceback.format_exception(type(e), e, e.__traceback__))
  return " <- caused by ".join(chain) + "\n" + tb[-1500:]


if __name__ == "__main__":
  if not os.path.exists(CONTENT_DIR):
    os.mkdir(CONTENT_DIR)

  sys.path.append(str(CONTENT_DIR))

  # Configure exception logging for this process (the Docker ENTRYPOINT is
  # this file), so that setup, tool-call and code-execution log_exception
  # calls write. The harness server configures its own log in its entrypoint.
  # The log lands alongside the results for the host to pick up.
  _exc_results_dir = os.path.join(str(CONTENT_DIR), "results")
  os.makedirs(_exc_results_dir, exist_ok=True)
  configure_exception_log(
      os.path.join(_exc_results_dir, EXCEPTION_LOG_FILENAME)
  )

  # setup_logging()
  # logger = logging.getLogger(__name__)
  # logger.info("Starting evaluation run")

  parser = argparse.ArgumentParser(description="Eval entrypoint")
  parser.add_argument(
      "--action_model",
      required=True,
      help=(
          'The primary model to evaluate (e.g., "gemini_3_1_pro_high"'
          ' or "provider/model_name").'
      ),
  )
  parser.add_argument(
      "--user_simulator_model",
      default=DEFAULT_USER_SIMULATOR_MODEL,
      help="The model that plays the user in multi-turn tasks.",
  )
  parser.add_argument(
      "--verifier_model",
      default=DEFAULT_VERIFIER_MODEL,
      help=(
          "The model for the evaluation verifiers (database, rubric, and"
          " inspection)."
      ),
  )
  parser.add_argument(
      "--eval_name", required=True, help="Name of the evaluation run"
  )
  parser.add_argument(
      "--result_model_name",
      default=None,
      help=(
          "Trusted host-resolved result directory identity. Benchmark"
          " orchestration uses this to bind vLLM results to preflight"
          " provenance."
      ),
  )
  parser.add_argument(
      "--vllm_profile",
      choices=("local", "hosted"),
      default=None,
      help="Explicit vLLM routing/trust profile selected by the host runner.",
  )
  parser.add_argument(
      "--vllm_routing_fingerprint",
      default=None,
      help="SHA-256 fingerprint of the host-certified vLLM route.",
  )
  parser.add_argument(
      "--agent",
      default="llm_agent",
      help=(
          'Specify the agent type to use ("llm_agent" or "harness_agent").'
          ' Defaults to "llm_agent".'
      ),
  )
  args = parser.parse_args()
  try:
    os.environ["MULTIVERSE_API_VERSION"] = get_api_version()
    if (
        "MULTIVERSE_IMAGE_API_VERSION" in os.environ
        or "MULTIVERSE_API_CONTENT_TAR" in os.environ
    ):
      validate_image_api_identity(image_environment=os.environ)
  except ValueError as error:
    parser.error(str(error))

  try:
    args.vllm_profile = validate_vllm_selection(
        (
            args.action_model,
            args.user_simulator_model,
            args.verifier_model,
        ),
        args.vllm_profile,
    )
  except ValueError as error:
    parser.error(str(error))
  if args.vllm_profile is None:
    if args.vllm_routing_fingerprint is not None:
      parser.error("--vllm_routing_fingerprint requires --vllm_profile")
    os.environ.pop(VLLM_PROFILE_ENV, None)
  else:
    if (
        re.fullmatch(r"[0-9a-f]{64}", str(args.vllm_routing_fingerprint or ""))
        is None
    ):
      parser.error(
          "--vllm_profile requires a preflight SHA-256"
          " --vllm_routing_fingerprint"
      )
    os.environ[VLLM_PROFILE_ENV] = args.vllm_profile

  with open(os.path.join(PROJECT_ROOT, "tool_use_metadata.json"), "r") as f:
    sample_task = normalize_task(json.loads(f.read()))

  print("Task ID: ", sample_task.get("task_id"))
  print("Model: ", args.action_model)

  # To run a sample file directly
  # with open(os.path.join(PROJECT_ROOT, "tmp_samples", "sample_348.json"), 'r') as f:
  #     sample_task = json.loads(f.read())

  # Canonical dir-safe name. Matches what the host-side runner computes for
  # this model, so the runner, container, and score step all agree on the
  # on-disk results path.
  expected_result_model_name = canonical_model_dir_name(
      args.action_model,
      vllm_profile=args.vllm_profile,
      vllm_routing_fingerprint=args.vllm_routing_fingerprint,
  )
  if args.result_model_name is not None:
    if (
        not args.result_model_name
        or args.result_model_name in {".", ".."}
        or os.path.basename(args.result_model_name) != args.result_model_name
        or "\x00" in args.result_model_name
    ):
      parser.error("--result_model_name must be one safe directory segment")
    if args.result_model_name != expected_result_model_name:
      parser.error(
          "--result_model_name does not match the selected model and vLLM"
          " routing identity"
      )
    resolved_model_name = args.result_model_name
  else:
    resolved_model_name = expected_result_model_name

  error_occurred = False
  error_type = None
  error_message = None
  error_disposition = None
  unresolved_failure = None
  security_diagnostic = None
  execution_record = None

  try:
    print(
        f"Starting evaluation for {sample_task['task_id']} with agent"
        f" {args.agent}"
    )
    execution_record = start_evaluation(
        sample_task,
        action_model=args.action_model,
        user_simulator_model=args.user_simulator_model,
        agent_type=args.agent,
    )
  except MaxToolLimitExceeded as e:
    error_type = "MaxToolLimitExceeded"
    error_message = str(e)
    error_occurred = True
    error_disposition = {
        "disposition": "setup_infra",
        "error_kind": "tool_schema_too_large",
        "phase": "setup",
    }
    print(f"Max tool limit exceeded for {sample_task['task_id']}: {e}")
    traceback.print_exc()
  except DBInitializationError as e:
    error_type = "DBInitializationError"
    error_message = str(e)
    error_occurred = True
    error_disposition = {
        "disposition": "setup_infra",
        "error_kind": "database_initialization",
        "phase": "setup",
    }
    print(f"DB initialization failed for {sample_task['task_id']}: {e}")
    traceback.print_exc()
  except OtherError as e:
    error_type = "OtherError"
    error_message = str(e)
    error_occurred = True
    error_disposition = {
        "disposition": "setup_infra",
        "error_kind": "setup_execution",
        "phase": "setup",
    }
    print(f"Execution failed for {sample_task['task_id']}: {e}")
    traceback.print_exc()
  except UnscoredExecutionError as e:
    error_type = type(e).__name__
    error_message = str(e)
    unresolved_failure = e.unresolved_failure_record()
    error_occurred = True
    print(
        "Unscored execution failure for"
        f" {sample_task['task_id']}: {unresolved_failure}: {e}"
    )
    traceback.print_exc()
  except EvaluationDispositionError as e:
    error_type = type(e).__name__
    error_message = str(e)
    error_disposition = e.disposition_record()
    error_occurred = True
    if isinstance(e, HarnessSecurityError):
      security_diagnostic = e.diagnostic_record()
    print(
        "Disposition-bearing evaluation failure for"
        f" {sample_task['task_id']}: {error_disposition}: {e}"
    )
    traceback.print_exc()
  except Exception as e:
    error_type = f"UnknownError: {type(e).__name__}"
    # str(e) is often empty for these (e.g. aiohttp's asyncio.TimeoutError);
    # capture the cause chain + traceback tail so the error isn't blank.
    error_message = _describe_exception(e)
    error_occurred = True
    # ``start_evaluation`` spans model calls, harness control, MultiVerse,
    # verification, and result finalization.  An HTTP-shaped exception at this
    # broad fallback boundary cannot be attributed to the selected provider.
    # Actual provider call sites classify their exceptions before they reach
    # here; every remaining untyped failure stays safely unresolved.
    unresolved_failure = UnresolvedFailure(
        error_kind="unclassified_exception",
        phase="evaluation",
    ).to_record()
    print(
        f"An error occurred during evaluation for {sample_task['task_id']}: {e}"
    )
    traceback.print_exc()

  if error_occurred and unresolved_failure is not None:
    print(
        "OUTPUT_UNRESOLVED_JSON:"
        f" {json.dumps(unresolved_failure, sort_keys=True)}"
    )
    sys.exit(_UNRESOLVED_EXECUTION_EXIT_CODE)
  elif error_occurred and error_disposition is not None:
    print(
        "OUTPUT_DISPOSITION_JSON:"
        f" {json.dumps(error_disposition, sort_keys=True)}"
    )
    if security_diagnostic is not None:
      print(
          "OUTPUT_SECURITY_DIAGNOSTIC_JSON:"
          f" {json.dumps(security_diagnostic, sort_keys=True)}"
      )
    exit_code = _DISPOSITION_EXIT_CODES[error_disposition["disposition"]]
    sys.exit(exit_code)
  else:
    # Container writes inputs-only .json. The host-side runner runs LLM
    # scoring afterwards via run_autoraters. This makes scoring
    # cheap (no Docker rerun) and keeps the container free of rater calls.
    result_data = (
        execution_record.to_dict()
        if isinstance(execution_record, ExecutionRecord)
        else evaluation_data
    )
    result_data["sample_id"] = clean_sample_id(
        str(sample_task.get("sample_id") or sample_task.get("task_id") or "")
    )
    output_path = save_inference_result(
        args.eval_name,
        resolved_model_name,
        result_data,
        user_simulator_model=args.user_simulator_model,
        agent_type=args.agent,
    )
    print(timing.summary())
    timing.reset()
    if output_path is None:
      print(
          'OUTPUT_DISPOSITION_JSON: {"disposition":"setup_infra",'
          '"error_kind":"result_persist_failed","phase":"persistence"}'
      )
      sys.exit(_DISPOSITION_EXIT_CODES["setup_infra"])
    if result_data.get("skipped") is True:
      disposition = EvaluationDisposition.from_mapping(
          result_data.get("failure_disposition")
      )
      if (
          disposition is None
          or result_data.get("skip_kind") != disposition.disposition
      ):
        invalid = UnresolvedFailure(
            error_kind="persisted_skip_invalid",
            phase="persistence",
        ).to_record()
        print(f"OUTPUT_UNRESOLVED_JSON: {json.dumps(invalid, sort_keys=True)}")
        sys.exit(_UNRESOLVED_EXECUTION_EXIT_CODE)
      print(
          "OUTPUT_DISPOSITION_JSON:"
          f" {json.dumps(disposition.to_record(), sort_keys=True)}"
      )
      security_diagnostic = result_data.get("security_diagnostic")
      if disposition.disposition == "security_failure" and isinstance(
          security_diagnostic, dict
      ):
        print(
            "OUTPUT_SECURITY_DIAGNOSTIC_JSON:"
            f" {json.dumps(security_diagnostic, sort_keys=True)}"
        )
      sys.exit(_DISPOSITION_EXIT_CODES[disposition.disposition])
