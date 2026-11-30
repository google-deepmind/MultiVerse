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

"""Paths, limits and other settings shared across the package."""

from datetime import datetime
from datetime import timezone
import logging
import os
from pathlib import Path
import uuid

# === Project Root ===
PROJECT_ROOT = Path(__file__).resolve().parent.parent

# === Paths ===
# The output folder holds the results, the logs, and the materialized tasks:
# output/ of the repository, or the folder of the --output option, which the
# commands set with set_output_dir before they use it. Read the paths as
# config.RESULTS_DIR and so on when they are used, never copied at import.
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "output"
OUTPUT_DIR = DEFAULT_OUTPUT_DIR
LOGS_DIR = OUTPUT_DIR / "logs"
RESULTS_DIR = OUTPUT_DIR / "results"
SAMPLES_DIR = OUTPUT_DIR / "samples"
CONTENT_DIR = PROJECT_ROOT
# One public Docker env file for all containers started by this runner.
EVAL_SETTINGS_FILE: str | None = None


def container_eval_env_args() -> list[str]:
  return ["--env-file", EVAL_SETTINGS_FILE] if EVAL_SETTINGS_FILE else []


def set_output_dir(
    path: str | os.PathLike[str], *, create: bool = True
) -> None:
  """Use `path` as the output folder: results, logs, and materialized tasks.

  Args:
    path: The folder.
    create: Whether to create its folders now. A command that only reads the
      folder (`multiverse view`, `multiverse submit`) leaves a mistyped path
      uncreated.
  """
  global OUTPUT_DIR, LOGS_DIR, RESULTS_DIR, SAMPLES_DIR, CURRENT_LOG_FILE
  OUTPUT_DIR = Path(path).expanduser().resolve()
  LOGS_DIR = OUTPUT_DIR / "logs"
  RESULTS_DIR = OUTPUT_DIR / "results"
  SAMPLES_DIR = OUTPUT_DIR / "samples"
  CURRENT_LOG_FILE = LOGS_DIR / CURRENT_LOG_FILE.name
  if create:
    for directory in (LOGS_DIR, RESULTS_DIR, SAMPLES_DIR):
      directory.mkdir(parents=True, exist_ok=True)


def output_arguments() -> list[str]:
  """Return `--output <folder>` for a command, or nothing for the default."""
  if OUTPUT_DIR == DEFAULT_OUTPUT_DIR:
    return []
  return ["--output", str(OUTPUT_DIR)]


# === Evaluation Parameters ===

# Maximum model invocations ("steps") allowed for one task, enforced live and
# uniformly across all agents. A "step" is one model invocation (one LLM
# generation): a parallel batch of N tool calls is one step, and a text-only /
# final-answer generation also counts. This is the only agent-neutral unit —
# every agent must call the model to act, and one call is one step. Exceeding
# it is recorded as a real agent failure. See utils/timing.ModelCallBudget.
# Applied as a single value to both ST and MT.
# Gold trajectories count tool calls, which can be batched within one model
# invocation; their lengths are not directly comparable to this step limit.
MAX_MODEL_CALLS_ALLOWED = 320
# --- Timeouts ---
# Cap on a single LLM request. Applied to all agent paths: bare harness agent
# (llm_wrapper/timeout.py), OpenHands SDK (OHLLM(timeout=...)), OpenClaw
# (idleTimeoutSeconds), OpenCode (timeout/chunkTimeout).
#
# A retry chain can take multiple request windows plus backoff. The separate
# turn/container deadlines below are liveness backstops, not scoring rules.
#
# `multiverse eval --model_call_timeout_seconds` sets it for a run through
# MODEL_CALL_TIMEOUT_ENV. The runner forwards the setting to the evaluation
# container, and it is recorded in the run metadata and in every result file,
# because a request that runs past it ends as a skipped case, never a score.
DEFAULT_LLM_CALL_TIMEOUT_SECONDS = 240
MIN_LLM_CALL_TIMEOUT_SECONDS = 1
MAX_LLM_CALL_TIMEOUT_SECONDS = 3600
MODEL_CALL_TIMEOUT_ENV = "MULTIVERSE_MODEL_CALL_TIMEOUT_SECONDS"


def model_call_timeout_seconds(environment=None) -> int:
  """Return the limit on one model request that the environment selects.

  An unset or empty setting selects the default. Any other value must be a
  whole number of seconds within the allowed range: a setting that is recorded
  with the results is never replaced silently.
  """
  environment = os.environ if environment is None else environment
  configured = str(environment.get(MODEL_CALL_TIMEOUT_ENV, "")).strip()
  if not configured:
    return DEFAULT_LLM_CALL_TIMEOUT_SECONDS
  try:
    seconds = int(configured)
  except ValueError:
    seconds = None
  if (
      seconds is None
      or not MIN_LLM_CALL_TIMEOUT_SECONDS
      <= seconds
      <= MAX_LLM_CALL_TIMEOUT_SECONDS
  ):
    raise ValueError(
        f"{MODEL_CALL_TIMEOUT_ENV} must be a whole number of seconds from"
        f" {MIN_LLM_CALL_TIMEOUT_SECONDS} to {MAX_LLM_CALL_TIMEOUT_SECONDS};"
        f" got {configured!r}"
    )
  return seconds


LLM_CALL_TIMEOUT_SECONDS = model_call_timeout_seconds()

# One per-tool-call budget for every harness. A call that runs past it ends the
# attempt at once as transient infrastructure; it is never scored.
TOOL_CALL_TIMEOUT_SECONDS = 360

# One absolute budget for a verifier model operation, including provider-slot
# admission, every request attempt, and retry backoff. The bounded environment
# override prevents an indefinitely running scorer while allowing time for
# provider backoff under concurrent load.
_DEFAULT_VERIFIER_DEADLINE_SECONDS = 1800.0
try:
  VERIFIER_DEADLINE_SECONDS = float(
      os.environ.get(
          "MULTIVERSE_VERIFIER_DEADLINE_SECONDS",
          str(_DEFAULT_VERIFIER_DEADLINE_SECONDS),
      )
  )
except (TypeError, ValueError, OverflowError):
  VERIFIER_DEADLINE_SECONDS = _DEFAULT_VERIFIER_DEADLINE_SECONDS
if not 1 <= VERIFIER_DEADLINE_SECONDS <= 1800:
  VERIFIER_DEADLINE_SECONDS = _DEFAULT_VERIFIER_DEADLINE_SECONDS

# Read timeout for one harness DB-snapshot fetch (`GET <control>/<module>/
# _db_state`). The harness server serialises the whole module JSON before the
# first byte, so this must cover serialisation of the LARGEST module, not
# network transfer. Large database snapshots can require substantial
# serialization time. The bounded override prevents a stalled fetch from
# hanging a sample indefinitely.
try:
  DB_STATE_TIMEOUT_SECONDS = float(
      os.environ.get("MULTIVERSE_DB_STATE_TIMEOUT_SECONDS", "60")
  )
except (TypeError, ValueError, OverflowError):
  DB_STATE_TIMEOUT_SECONDS = 60.0
if not 1 <= DB_STATE_TIMEOUT_SECONDS <= 900:
  DB_STATE_TIMEOUT_SECONDS = 60.0

# One wall-clock budget for a sample's final-assertion program, enforced on
# every execution path: in-process for the bare harness agent and as the total client
# wait on POST /_control/run_assertions for tool-server harnesses. The budget
# accommodates long-running assertions under concurrent load. Exceeding it
# is transient_infra on every path, never a scored assertion failure.
FINAL_ASSERTION_BUDGET_SECONDS = 30 * 60

# A blocking harness turn/process is stopped after two hours. Expiration is a
# typed transient-infrastructure outcome and is retried; it never becomes a
# scored model failure. The outer eval-container deadline allows several MT
# turns plus teardown/scoring and is classified by the benchmark runner.
AGENT_TURN_DEADLINE_SECONDS = 2 * 60 * 60
EVAL_CONTAINER_DEADLINE_SECONDS = 6 * 60 * 60


def sample_is_multiturn(user_simulation_metadata) -> bool:
  """The ST vs MT split for a sample, from its user_simulation_metadata.

  True for a multi-turn conversation: non-empty `user_goals`. (task setup
  builds the multi-turn config
  from the same field; this is the lightweight boolean for callers that only
  need the turn type — selection and viewer metadata.)
  """
  usm = user_simulation_metadata or {}
  return bool(usm.get("user_goals"))


def resolve_turn_deadline(agent_config: dict) -> int:
  """Resolve the harness/process liveness deadline for one agent turn."""
  explicit = agent_config.get("turn_deadline_seconds")
  if explicit is not None:
    return int(explicit)
  return AGENT_TURN_DEADLINE_SECONDS


# === Liveness Watchdog ===
# Maximum allowed gap between progress signals (LLM call returns, tool returns,
# phase transitions). Active runs heartbeat constantly via the TimingCollector
# context managers; a gap longer than this means the run is hung in an
# unprotected code path (e.g. pre-flight setup, slow-drip HTTP read, SDK
# tokenization). Sits above the worst legit single LLM call + retry backoff and
# well below the container kill. Only enforced when the watchdog is started
# (opt-in — see utils/watchdog.start).
WATCHDOG_INACTIVITY_THRESHOLD = 600  # seconds (10 minutes)

# === Run Metadata ===
RUN_ID = uuid.uuid4().hex[:8]  # Short per-process run identifier
# Microseconds establish chronology between runs started in the same second.
# The timestamp is in UTC, so result timestamps sort on the same basis on
# every host, and a change of the local clock cannot put a later run before
# an earlier one. RUN_ID is a collision tie-breaker for equal clock readings;
# it is deliberately not treated as an ordering signal. See results/paths.py
# and results/metadata.py, which parse and order this timestamp.
RUN_TIMESTAMP = (
    f"{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}-{RUN_ID}"
)
CURRENT_LOG_FILE = LOGS_DIR / f"eval_run_{RUN_TIMESTAMP}.log"

# === Logging ===
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").strip().upper()
if LOG_LEVEL not in logging.getLevelNamesMapping():
  LOG_LEVEL = "INFO"
LOG_TO_FILE = True  # Always true since we use CURRENT_LOG_FILE
