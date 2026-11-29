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

"""Coordinate one task's execution from prepared runtime to final record."""

import copy
import os
from timeit import default_timer as timer
from typing import List
from typing import Optional

from tenacity import RetryError

from multiverse.agents.agent_factory import create_agent
from multiverse.agents.end_user_harness_agent import EndUserHarnessAgent
from multiverse.config import AGENT_TURN_DEADLINE_SECONDS
from multiverse.config import FINAL_ASSERTION_BUDGET_SECONDS
from multiverse.config import LLM_CALL_TIMEOUT_SECONDS
from multiverse.config import MAX_MODEL_CALLS_ALLOWED
from multiverse.config import MAX_PROGRAM_EXECUTIONS
from multiverse.config import PROJECT_ROOT
from multiverse.config import WATCHDOG_INACTIVITY_THRESHOLD
from multiverse.credentials.environment import EnvConfig
from multiverse.exceptions import EvaluationDispositionError
from multiverse.exceptions import HarnessSecurityError
from multiverse.exceptions import is_expected_scored_agent_abort
from multiverse.exceptions import provider_infra_disposition_from_exception
from multiverse.exceptions import ScoreableModelError
from multiverse.exceptions import TransientInfrastructureError
from multiverse.exceptions import UnscoredExecutionError
from multiverse.execution.evaluation_state import evaluation_data
from multiverse.execution.finalization import FinalizationSupport
from multiverse.execution.multi_turn import MultiTurnPolicy
from multiverse.execution.prompt_composition import build_action_system_prompt
from multiverse.execution.prompt_composition import build_user_prompt_with_developer_instruction
from multiverse.execution.prompt_composition import developer_instruction_in_system
from multiverse.execution.prompt_composition import developer_instruction_placement
from multiverse.execution.record import agent_token_usage_from_history
from multiverse.execution.record import ExecutionRecord
from multiverse.execution.record import step_and_tool_call_counts_from_history
from multiverse.execution.record import token_usage_of_calls
from multiverse.execution.replay import ReplaySupport
from multiverse.execution.response_normalization import is_empty_response_text
from multiverse.execution.single_turn import SingleTurnPolicy
from multiverse.execution.task_runtime import prepare_task_runtime
from multiverse.execution.turn import AgentStepResult
from multiverse.harnesses.openclaw.projection import OPENCLAW_TRACE_POLICY
from multiverse.model_registry.model_config import get_provider_for_model_ref
from multiverse.providers.messages import AIMessage
from multiverse.providers.messages import HumanMessage
from multiverse.providers.messages import messages_to_dict
from multiverse.providers.messages import SystemMessage
from multiverse.providers.model_factory import ModelFactory
from multiverse.utils import watchdog
from multiverse.utils.error_gate import classify_agent_model_error
from multiverse.utils.model_utils import get_model_name
from multiverse.utils.notebook_utils import execute_assertion_code_within_budget
from multiverse.utils.timing import ModelCallBudgetExceeded
from multiverse.utils.timing import timing

env_path = PROJECT_ROOT / ".env"
EnvConfig.load(env_path)


# Canonical prefixes recorded on `state.model_execution_error` for the
# agent-side model failures we classify as real (scored) failures rather than
# infra skips. Kept as plain phrases so they survive into the saved
# `[run aborted] …` marker and are recognized by the in-loop
# classification site.
JSON_DECODE_ERROR_PHRASE = "json decode error"
CONTEXT_WINDOW_ERROR_PHRASE = "context length exceeded"
TURN_DEADLINE_ERROR_PHRASE = "turn deadline exceeded"

_TERMINATION_ERROR_PREFIXES = {
    "json_decode": JSON_DECODE_ERROR_PHRASE,
    "context_window": CONTEXT_WINDOW_ERROR_PHRASE,
    "content_filter": "content filter",
    "output_limit": "output limit",
    "policy_block": "policy block",
    "turn_deadline": TURN_DEADLINE_ERROR_PHRASE,
}


def provider_aware_error_text(exc: BaseException) -> str:
  """Human diagnostic text; never a skip-classification channel."""
  return str(exc)


def harness_model_call_count_from_history(history: List) -> int:
  """Count native harness turns, collapsing projected semantic batches.

  Harness reconciliation may project one native assistant turn into several
  ``ai`` messages so ordered MultiVerse child-call batches remain visible to
  the scorer. Those messages share a trusted ``native_turn_id`` and carry
  batch index/count metadata. They are one model generation for accounting,
  not one generation per projected message. Messages without such metadata
  each remain one best-effort history step.
  """
  count = 0
  seen_split_turn_ids = set()
  seen_v2_turns = set()
  for message in history or []:
    if not isinstance(message, dict) or message.get("type") != "ai":
      continue
    data = message.get("data", {}) or {}
    if not isinstance(data, dict):
      count += 1
      continue
    if data.get("trace_projection_version") == 2:
      native_turn_id = data.get("native_turn_id")
      native_turn_index = data.get("native_turn_index")
      projection_role = data.get("projection_role")
      native_turn = (native_turn_index, native_turn_id)
      if (
          projection_role == "native_turn_start"
          and isinstance(native_turn_id, str)
          and type(native_turn_index) is int
          and native_turn not in seen_v2_turns
      ):
        seen_v2_turns.add(native_turn)
        count += 1
      continue
    native_turn_id = data.get("native_turn_id")
    batch_index = data.get("semantic_batch_index")
    batch_count = data.get("semantic_batch_count")
    is_split_batch = (
        isinstance(native_turn_id, str)
        and bool(native_turn_id)
        and isinstance(batch_index, int)
        and not isinstance(batch_index, bool)
        and isinstance(batch_count, int)
        and not isinstance(batch_count, bool)
        and batch_count > 1
        and 0 <= batch_index < batch_count
    )
    if not is_split_batch:
      count += 1
      continue
    if native_turn_id not in seen_split_turn_ids:
      seen_split_turn_ids.add(native_turn_id)
      count += 1
  return count


def resolve_number_of_model_calls(
    enforced: Optional[int], history_steps: int
) -> int:
  """Use accumulated runtime accounting, with history only as a fallback.

  ``enforced`` is the ModelCallBudget's accumulated count: the same
  harness/runtime count that enforcement used. When its evidence is complete,
  it is authoritative even when it is zero.

  Canonical history is not generally interchangeable with model calls: it may
  split one native assistant generation into several semantic tool-call
  messages (for example, an OpenClaw parallel batch), while a harness-owned
  terminal action can also be represented by both native activity and the
  returned outer response. Incomplete harness steps therefore fold their own
  normalized appended-history slice into ``enforced`` at accounting time.
  Once a budget exists, that per-step accumulation is the best available
  runtime count and must not be compared with the whole mixed history again.
  Without a budget (notably replay-only execution), the history step count is
  the fallback.
  """
  if enforced is None:
    return history_steps
  return enforced


def resumed_model_call_publication_baseline(
    agent_type: str, history: List
) -> int:
  """Best available prior-call count for a resumed serialized history.

  Harness histories collapse explicit semantic projections and count each
  untagged AI entry as one step. LLM-agent histories have one AI entry per
  invocation.
  """
  if agent_type == "end_user_harness_agent":
    return harness_model_call_count_from_history(history)
  steps, _ = step_and_tool_call_counts_from_history(history)
  return steps


def is_empty_final_response(final_response_text) -> bool:
  """True when the run's final answer is effectively empty."""
  return is_empty_response_text(final_response_text)


def termination_reason_from_error_text(err_text: str) -> Optional[str]:
  """Map a recorded `model_execution_error` string to "json_decode" /
  "context_window", or None (the save-time chain's fall-through then labels
  unrecognized errors "malformed" — which is where provider moderation
  rejections deliberately land). Recognizes both the canonical phrases set by
  the step-site handlers and the raw provider messages that arrive via
  RetryError (e.g. litellm's "maximum context length (131072)")."""
  low = err_text.lower()
  # An error-gate MALFORMED verdict is authoritative: its
  # free-text reason often MENTIONS other categories in negation ("...rather
  # than an infrastructure or context window failure"). Do not let the
  # substring scan below override the explicit category. Malformed verdicts
  # fall through to the save-time chain's malformed label untouched.
  if low.startswith("[error_gate] malformed:"):
    return None
  if JSON_DECODE_ERROR_PHRASE in low or "jsondecodeerror" in low:
    return "json_decode"
  if low.startswith(TURN_DEADLINE_ERROR_PHRASE):
    return "turn_deadline"
  for reason in ("content_filter", "output_limit", "policy_block"):
    if low.startswith(_TERMINATION_ERROR_PREFIXES[reason]):
      return reason
  if (
      CONTEXT_WINDOW_ERROR_PHRASE in low
      or "contextwindowexceeded" in low
      or "context length" in low
      or "context window" in low
      or "maximum context" in low
      # Anthropic-style phrasing, raised by bare_harness_agent as
      # Exception("Prompt too long error: ...").
      or "prompt is too long" in low
      or "prompt too long" in low
      # Gemini's 400 INVALID_ARGUMENT wording ("The input token count exceeds
      # the maximum number of tokens allowed 1048576").
      or "input token count exceeds" in low
      # OpenClaw's gateway wording, returned AS the response body ("Context
      # overflow: prompt too large for the model. Try /reset ..."). This is
      # context exhaustion, not a provider-side infrastructure failure.
      or "context overflow" in low
      or "prompt too large" in low
  ):
    return "context_window"
  return None


class EvaluationConfig:
  """Configuration class for evaluation parameters."""

  def __init__(self, model_name, agent_type="bare_harness_agent"):
    self.max_program_executions = MAX_PROGRAM_EXECUTIONS
    self.max_model_calls_allowed = MAX_MODEL_CALLS_ALLOWED
    self.model_name = model_name
    self.agent_type = agent_type


class EvaluationState:
  """Class to manage evaluation state and results."""

  def __init__(self):
    self.program_execution = 1
    self.steps = 1
    # Conversation turns: ST is single-turn (reported as 1); for MT this counts
    # the action-agent turns (one per user-sim/action-agent exchange).
    self.turns = 0
    self.final_assertion_errors = []
    self.conversation_history = []
    self.user_agent_history = []
    # The usage of each user-simulator model call (see `collect_usage`).
    self.user_simulator_usages = []
    self.action_agent_history = []
    self.final_assertion_passed = False
    self.model_execution_error = None
    # Trusted machine-readable disposition captured while the exception
    # object still exists. Never reconstructed from model/tool prose.
    self.failure_disposition = None
    # Retain the original typed exception as well as its serialized record.
    # Security diagnostics and exact exception identity are otherwise lost
    # when the action loop finishes building its detailed skipped trajectory.
    self.failure_disposition_exception = None
    # A trusted non-infrastructure terminal failure. This is kept separate
    # from failure_disposition because it must leave the cell unresolved,
    # rather than authorize a public skipped-result category.
    self.execution_failure = None
    self.start_time = None
    self.end_time = None
    # MT history resumption
    self.resumed_from_history = False  # Flag indicating MT history was restored

  def get_elapsed_time(self) -> str:
    """Calculate and return elapsed time in MM:SS format."""
    if self.start_time and self.end_time:
      elapsed = self.end_time - self.start_time
      minutes, seconds = divmod(int(elapsed), 60)
      return f"{minutes:02d}:{seconds:02d} minutes"
    return "00:00 minutes"


class NotebookExecutor:
  """Class responsible for notebook cell execution."""

  @staticmethod
  def execute_final_assertions(
      final_assertion_cells,
  ) -> tuple[bool, str, int | None]:
    """Execute final assertion cells and return success status with failing line.

    Returns:
      Tuple of (success, error_message, failing_line_number).
    """
    return execute_assertion_code_within_budget(
        final_assertion_cells, FINAL_ASSERTION_BUDGET_SECONDS
    )


class EvaluationOrchestrator(
    ReplaySupport, SingleTurnPolicy, MultiTurnPolicy, FinalizationSupport
):
  """Main orchestrator class for the evaluation process."""

  def __init__(
      self, config: EvaluationConfig, dataset: str, user_simulator_model: str
  ):
    self.config = config
    self.state = EvaluationState()
    self.agent = None
    self.bare_harness_agent = None  # used for user simulation and inspection
    self.notebook_executor = NotebookExecutor()
    self.dataset = dataset
    self.user_simulator_model = user_simulator_model
    self.is_multiturn_sample = False
    self.MT_configuration = {}
    self.ST_configuration = {}
    self.initial_conversation_history = (
        []
    )  # Optional: for trajectory resumption
    self.replay_only = (
        False  # Skip LLM calls, just replay tool calls and run assertions
    )
    print(
        "EvaluationOrchestrator initialized with action_model:"
        f" {config.model_name}, user_simulator_model: {user_simulator_model}"
    )

  def setup_evaluation(
      self,
      model: str,
      agent_type: str = "bare_harness_agent",
  ):
    """Setup the evaluation environment."""
    # Setup environment
    prepared_runtime = prepare_task_runtime(
        self.dataset,
        model,
        self.user_simulator_model,
        agent_type=agent_type,
    )
    ST_configuration = prepared_runtime.single_turn_configuration
    MT_configuration = prepared_runtime.multi_turn_configuration
    developer_instruction_text = prepared_runtime.developer_instruction_text
    final_assertion_cells = prepared_runtime.final_assertion_cells
    modules = prepared_runtime.modules
    is_cursor_sample = prepared_runtime.is_cursor_sample
    self.initial_conversation_history = (
        prepared_runtime.initial_conversation_history
    )
    self.replay_only = prepared_runtime.replay_only

    if len(modules) == 0:
      raise Exception(
          "Execution halted: No required modules were identified in the"
          " notebook."
      )

    self.is_multiturn_sample = prepared_runtime.is_multiturn_sample
    self.ST_configuration = ST_configuration
    self.MT_configuration = MT_configuration

    # Defence in depth only. The authoritative attachment check runs in
    # task_runtime the moment additional_data is read, because ST_configuration
    # never carries it (it holds the rendered prompt), so checking here alone
    # covered MT and silently missed every single-turn sample.
    from multiverse.utils.misc_utils import reject_unsupported_attachment

    for _config in (ST_configuration, MT_configuration):
      if isinstance(_config, dict):
        reject_unsupported_attachment(_config.get("additional_data"))

    # Get developer instructions from evaluation_data
    global_context_variables = evaluation_data.get("global_context_variables")

    agent_config = {"agent_type": self.config.agent_type, "model": model}
    bare_harness_agent_config = {
        "agent_type": "bare_harness_agent",
        "model": self.user_simulator_model,
    }

    if self.is_multiturn_sample:
      print("### Starting MT Evaluation ###\n")
      agent_config["MT_configuration"] = MT_configuration
      bare_harness_agent_config["MT_configuration"] = MT_configuration
    else:
      print("### Starting ST Evaluation ###\n")
      agent_config["ST_configuration"] = ST_configuration
      bare_harness_agent_config["ST_configuration"] = ST_configuration

    # The end-user harness agent constructs its system prompt at instantiation.
    if agent_type == "end_user_harness_agent":
      agent_config["developer_instruction_text"] = developer_instruction_text
      agent_config["global_context_variables"] = global_context_variables
      agent_config["is_multiturn_sample"] = self.is_multiturn_sample
      agent_config["is_cursor_sample"] = is_cursor_sample
      # With the end-user harness agent, ST_configuration["agent"] is None, so the
      # bare_harness_agent (used for inspection and user sim) needs an explicit LLM.
      if not self.is_multiturn_sample:
        bare_harness_agent_config["model_obj"] = ModelFactory.get_llm(
            self.user_simulator_model
        )

      # Harness agent config from environment variables
      agent_config["harness_type"] = os.environ.get("HARNESS_TYPE", "opencode")
      agent_config["harness_url"] = os.environ.get(
          "HARNESS_URL", "http://localhost:4096"
      )
      agent_config["harness_control_url"] = os.environ.get(
          "HARNESS_CONTROL_URL", "http://localhost:7018"
      )
      agent_config["harness_rest_url"] = os.environ.get("HARNESS_REST_URL", "")
      agent_config["harness_token"] = os.environ.get("HARNESS_TOKEN", "")
      agent_config["harness_container"] = os.environ.get(
          "HARNESS_CONTAINER", "openhands-harness"
      )
      # Read-only mount of the OpenClaw config dir (set by the lifecycle for the
      # openclaw harness) — EndUserHarnessAgent reads the session transcript JSONL
      # from here to reconstruct per-turn tool-call grouping.
      agent_config["openclaw_config_dir"] = os.environ.get(
          "OPENCLAW_CONFIG_DIR", ""
      )
      agent_config["openclaw_sessions_dir"] = os.environ.get(
          "OPENCLAW_SESSIONS_DIR", ""
      )
      agent_config["openclaw_logs_dir"] = os.environ.get(
          "OPENCLAW_LOGS_DIR", ""
      )
      agent_config["openclaw_session_key"] = os.environ.get(
          "OPENCLAW_SESSION_KEY", ""
      )
      agent_config["openclaw_session_id"] = os.environ.get(
          "OPENCLAW_SESSION_ID", ""
      )
      agent_config["openclaw_transcript_filename"] = os.environ.get(
          "OPENCLAW_TRANSCRIPT_FILENAME", ""
      )
      agent_config["openclaw_run_id"] = os.environ.get("OPENCLAW_RUN_ID", "")
      agent_config["openclaw_sample_id"] = os.environ.get(
          "OPENCLAW_SAMPLE_ID", ""
      )
      agent_config["openclaw_side_effect_policy_digest"] = os.environ.get(
          "OPENCLAW_SIDE_EFFECT_POLICY_DIGEST", ""
      )
      agent_config["openclaw_terminal"] = {
          "gate_control_url": os.environ.get("OPENCLAW_GATE_CONTROL_URL", ""),
          "gate_control_key_file": os.environ.get(
              "OPENCLAW_GATE_CONTROL_KEY_FILE", ""
          ),
          "cleanup_control_url": os.environ.get(
              "OPENCLAW_CLEANUP_CONTROL_URL", ""
          ),
          "cleanup_control_key_file": os.environ.get(
              "OPENCLAW_CLEANUP_CONTROL_KEY_FILE", ""
          ),
          "multiverse_control_url": (
              os.environ.get("HARNESS_CONTROL_URL", "").rstrip("/")
              + "/_control"
          ),
          "multiverse_control_token": os.environ.get("CONTROL_TOKEN", ""),
      }
      # Verify the full worker-written system suffix in both DI placements.
      agent_config["harness_system_prompt_digest"] = os.environ.get(
          "MULTIVERSE_HARNESS_SYSTEM_PROMPT_DIGEST", ""
      )
      agent_config["developer_instruction_channel"] = os.environ.get(
          "MULTIVERSE_DEVELOPER_INSTRUCTION_CHANNEL", ""
      )
      # Hermes-only: when set, EndUserHarnessAgent prepends SELF_IMPROVING_NUDGE
      # to every prompt so the agent knows skill_manage is available.
      agent_config["hermes_self_improving"] = (
          os.environ.get("HERMES_SELF_IMPROVING", "false").lower() == "true"
      )

    # Plumb the model-call cap into the agent so harness watchdogs can stop
    # runaway model loops mid-run.
    agent_config["max_model_calls_allowed"] = (
        self.config.max_model_calls_allowed
    )
    # Generous liveness backstop for blocking harness/process turns. Expiry is
    # typed transient infrastructure, never a scored benchmark timeout.
    agent_config["turn_deadline_seconds"] = AGENT_TURN_DEADLINE_SECONDS
    self.agent = create_agent(agent_config, modules)
    print(
        "Action Agent (self.agent) initialized with model:"
        f" {agent_config.get('model')}"
    )
    self.bare_harness_agent = create_agent(bare_harness_agent_config, modules)
    print(
        "User Simulation/Evaluation Agent (self.bare_harness_agent)"
        f" initialized with model: {bare_harness_agent_config.get('model')}"
        " (intended user simulator model)"
    )

    return (
        final_assertion_cells,
        modules,
        is_cursor_sample,
        developer_instruction_text,
        global_context_variables,
    )

  def _run_final_assertion_check(
      self,
      final_assertion_cells,
      evaluation_data,
  ) -> None:
    """Execute final assertions and update state in place.

    Routes through EndUserHarnessAgent.run_final_assertions for harness runs (state
    lives in the harness process), otherwise exec's locally via
    NotebookExecutor. When there are no assertion cells, it records a final
    assertion error and returns. Callers should wrap this in
    timing.time_phase("final_assertions") to record duration.
    """
    if isinstance(self.agent, EndUserHarnessAgent):
      self._seal_harness_inference(evaluation_data)

    # Assertions are arbitrary Python and may mutate connector state while
    # checking it. Freeze the agent-produced state after inference is sealed
    # but before any assertion code runs, so verifier activity cannot leak
    # into the DB diff used for scoring.
    self._freeze_final_db_state(evaluation_data)

    if not len(final_assertion_cells):
      error_msg = "No Final Assertion Cell Block"
      self.state.final_assertion_errors.append(error_msg)
      return

    if isinstance(self.agent, EndUserHarnessAgent):
      success, message, failing_line = self.agent.run_final_assertions(
          final_assertion_cells
      )
    else:
      success, message, failing_line = (
          self.notebook_executor.execute_final_assertions(final_assertion_cells)
      )

    if success:
      self.state.final_assertion_passed = True
    else:
      self.state.final_assertion_errors.append(message)
      if failing_line is not None and evaluation_data is not None:
        evaluation_data["assertion_failing_line"] = failing_line

  def _seal_harness_inference(self, target: dict) -> None:
    """Seal a harness and retain untrusted raw evidence for host validation."""
    state = self.agent.seal_inference()
    if not isinstance(state, dict):
      return
    runtime = getattr(self.agent, "_openclaw_runtime", None)
    if runtime is None:
      return
    target["multiverse_trace_projection_capture"] = {
        "schema_version": 1,
        "policy": OPENCLAW_TRACE_POLICY,
        "evidence_status": runtime.projection_evidence_status,
    }
    projection_ledger = state.get("projection_ledger")
    if isinstance(projection_ledger, dict):
      target["multiverse_trace_projection_evidence"] = copy.deepcopy(
          projection_ledger
      )

  def _freeze_final_db_state(self, evaluation_data) -> None:
    """Capture the scoring snapshot once, before verifier code can mutate DBs."""
    if evaluation_data.get("final_db_state") is not None:
      return

    modules = getattr(self, "_evaluation_modules", None)
    if modules is None:
      # Some policy unit tests exercise the assertion helper without running
      # setup_evaluation. Production runs always install this tuple below.
      return

    final_state = self._capture_db_state(modules, "final (pre-assertion)")
    evaluation_data["final_db_state"] = copy.deepcopy(final_state)

  def initialize_chat_history(
      self,
      query: str,
      model: str,
      is_cursor_sample: bool,
      developer_instruction_text: Optional[str] = None,
      global_context_variables: Optional[str] = None,
      modules: Optional[List[str]] = None,
  ):
    # Placement is configurable for every agent type: under "user" the DI
    # block leaves the system prompt and rides the first user turn instead.
    system_instruction = build_action_system_prompt(
        is_multiturn=False,
        is_cursor=is_cursor_sample,
        model_name=model,
        developer_instruction_text=developer_instruction_text,
        global_context_variables=global_context_variables,
        include_developer_instruction=developer_instruction_in_system(),
    )
    query = build_user_prompt_with_developer_instruction(
        query, developer_instruction_text
    )

    self.state.conversation_history.append(
        SystemMessage(content=system_instruction)
    )
    self.state.conversation_history.append(HumanMessage(content=query))

  def execute_model_call(self):
    """Execute the LLM call."""
    print(f"\n### Step no {self.state.steps} ###\n")
    step = self._invoke_action_agent(self.state.conversation_history)
    if not step.completed:
      return step.model_response, step.response

    model_response = step.model_response
    response = step.response
    self.state.conversation_history.append(model_response)

    print("\n### Model Response ###\n")
    print(model_response.content)

    return model_response, response

  def _invoke_action_agent(
      self,
      history,
      *,
      call_type: Optional[str] = None,
      runtime_context: str = "",
  ) -> AgentStepResult:
    """Invoke one action-model step with shared trusted error handling."""
    # Save-time model-call accounting must distinguish a terminally completed
    # adapter response from a handled mid-turn abort. In MT the latter returns
    # before `_account_action_step`, so this marker is also the only indication
    # that the cumulative budget may be incomplete.
    self._last_action_step_completed = False
    self._last_harness_history_model_call_delta = 0
    harness_history_start = None
    if getattr(self.config, "agent_type", "") == "end_user_harness_agent":
      # EndUserHarnessAgent appends reconciled native turns directly to the history
      # it receives. Snapshot the list boundary rather than subtracting two
      # whole-history counts: native_turn_ids in a resumed prefix may collide
      # with new ids, and the normalizer intentionally de-duplicates split
      # batches within the slice it is given.
      harness_history_start = len(history)
    try:
      if call_type is None:
        model_response, response = self.agent.step(history)
      else:
        model_response, response = self.agent.step(history, call_type=call_type)
      self._last_action_step_completed = True
      return AgentStepResult(
          model_response=model_response,
          response=response,
          completed=True,
      )
    except RetryError as e:
      original_exception = e.last_attempt.exception()
      if not self._record_expected_agent_exception(original_exception):
        raise
      print(
          f"Handled model execution error: {self.state.model_execution_error}"
      )
      return AgentStepResult(
          model_response=AIMessage(content=""),
          response=self._agent_last_usage_response(),
          completed=False,
      )
    except RuntimeError as e:
      # Route through provider_aware_error_text — NOT bare str(e): provider
      # errors also arrive as RuntimeError subclasses (the OpenHands SDK
      # wraps litellm.RateLimitError in ConversationRunError), and their
      # messages can exceed error_gate's error-body length gate. Preserve
      # provider evidence so these failures are not classified as malformed.
      # Limit/timeout/gate strings carry no
      # provider evidence and pass through byte-identical.
      if not self._record_expected_agent_exception(e):
        raise
      print(
          f"Handled runtime error{runtime_context}:"
          f" {self.state.model_execution_error}"
      )
      return AgentStepResult(
          model_response=AIMessage(content=""),
          response=self._agent_last_usage_response(),
          completed=False,
      )
    except Exception as e:  # noqa: BLE001 - classify known agent-side failures
      if not self._record_expected_agent_exception(e):
        raise
      return AgentStepResult(
          model_response=AIMessage(content=""),
          response=self._agent_last_usage_response(),
          completed=False,
      )
    finally:
      if harness_history_start is not None:
        appended = history[harness_history_start:]
        self._last_harness_history_model_call_delta = (
            harness_model_call_count_from_history(messages_to_dict(appended))
        )

  def _agent_last_usage_response(self):
    """Build a response dict from the action agent's last per-step usage.

    `execute_model_call` returns this on its exception paths (e.g. a harness
    timeout / model-call abort) so the model-call count and the saved
    `number_of_model_calls` reflect the work the agent actually did before it
    failed, instead of `_model_calls_from_response`'s default of 1. Harness
    backends stash the real state.db usage on `self.agent._last_usage` (the
    hermes watchdog keeps it current even on a timeout). Returns ``{}`` when
    no usable usage was reported, so the default-1 behaviour is unchanged for
    the bare harness agent and any path that produced no usage.
    """
    usage = getattr(self.agent, "_last_usage", None)
    # model_calls counts too: an abort-path stash may have a real call count
    # with zero tokens (e.g. the gateway usage endpoint was unreachable) —
    # gating on tokens alone dropped the calls and the step reported the
    # default of 1.
    if isinstance(usage, dict) and (
        usage.get("total_tokens")
        or usage.get("model_calls")
        or usage.get("model_calls_complete") is True
    ):
      return {"usage": dict(usage)}
    return {}

  def _record_runtime_exception(self, exc: BaseException) -> bool:
    """Record diagnostic text plus trusted structured disposition, if any."""
    self.state.model_execution_error = provider_aware_error_text(exc)
    provider = get_provider_for_model_ref(self.config.model_name)
    self.state.failure_disposition = provider_infra_disposition_from_exception(
        exc,
        provider=provider,
        allow_generic_transport=False,
    )
    if isinstance(exc, EvaluationDispositionError):
      self.state.failure_disposition_exception = exc
    elif self.state.failure_disposition is not None:
      record = self.state.failure_disposition
      self.state.failure_disposition_exception = EvaluationDispositionError(
          "structured provider failure at action-agent boundary",
          **{**record, "phase": record.get("phase") or "model_call"},
      )
    else:
      self.state.failure_disposition_exception = None
    return self.state.failure_disposition is not None

  @staticmethod
  def _model_calls_from_response(response):
    """Number of model invocations a step()/execute_model_call represents.

    The model-call budget unit. The harnesses run many invocations inside a
    single step() and report the real number under `usage["model_calls"]`, so
    that value is used when present. The bare harness agent does exactly one invocation
    per call and reports no such key — and its `usage` is a provider object
    that may be absent entirely when no usage_metadata was attached — so the
    default is 1 (one call happened). `usage` may be a plain dict or a
    provider usage object, hence the guarded `.get`.
    """
    usage = (response or {}).get("usage", {}) or {}
    try:
      mc = usage.get("model_calls")
    except AttributeError:
      mc = None
    if mc is None:
      # No explicit count → exactly one model invocation (the LLM-agent path,
      # whether or not provider usage was attached).
      return 1
    return int(mc or 0)

  @staticmethod
  def _model_call_count_is_complete(response) -> bool:
    """Whether an adapter certifies its model-call count as complete."""
    usage = (response or {}).get("usage", {}) or {}
    try:
      return usage.get("model_calls_complete") is True
    except AttributeError:
      return False

  def _record_agent_model_error(self, exc: Exception) -> bool:
    """Record a known agent-side model error with its trusted score authority.

    Returns True if `exc` was recognized and recorded (caller should terminate
    the step gracefully), False otherwise (caller should re-raise)."""
    if isinstance(exc, UnscoredExecutionError):
      self.state.model_execution_error = str(exc)
      self.state.execution_failure = exc
      print(
          "Handled trusted unresolved execution failure:"
          f" {self.state.model_execution_error}"
      )
      return True

    # An explicit model-output classification is the only score authority
    # that may outrank infrastructure detection. For every untyped wrapper,
    # inspect trusted provider/adapter evidence first: a worker-protocol error
    # may retain JSONDecodeError as its low-level cause, but that does not make
    # the model's output malformed.
    if isinstance(exc, ScoreableModelError):
      kind = classify_agent_model_error(exc)
    else:
      previous_error = self.state.model_execution_error
      previous_disposition = self.state.failure_disposition
      previous_disposition_exception = self.state.failure_disposition_exception
      if self._record_runtime_exception(exc):
        print(
            "Handled structured provider infrastructure error:"
            f" {self.state.model_execution_error}"
        )
        return True
      self.state.model_execution_error = previous_error
      self.state.failure_disposition = previous_disposition
      self.state.failure_disposition_exception = previous_disposition_exception
      kind = classify_agent_model_error(exc)
    if kind is None:
      return False
    # "malformed" has no canonical prefix: the save-time chain's fall-through
    # labels any recorded-but-unrecognized error text "malformed", so the raw
    # provider message is preserved verbatim in termination_error.
    prefix = _TERMINATION_ERROR_PREFIXES.get(kind)
    self.state.model_execution_error = (
        f"{prefix}: {exc}" if prefix else str(exc)
    )
    scoreable_model_failure = kind in {
        "context_window",
        "content_filter",
        "json_decode",
        "malformed",
        "output_limit",
        "policy_block",
    }
    if not scoreable_model_failure:
      provider = get_provider_for_model_ref(self.config.model_name)
      self.state.execution_failure = UnscoredExecutionError(
          error_kind=kind,
          phase="model_call",
          detail=str(exc),
          provider=provider if provider != "unknown" else None,
      )
    print(f"Handled {kind} model error: {self.state.model_execution_error}")
    return True

  def _record_expected_agent_exception(self, exc: Exception) -> bool:
    """Record only failures proven to be provider- or model-caused."""
    if self._record_agent_model_error(exc):
      return True
    if not is_expected_scored_agent_abort(exc):
      return False
    self.state.model_execution_error = str(exc)
    if self.state.model_execution_error.startswith("[error_gate] malformed:"):
      provider = get_provider_for_model_ref(self.config.model_name)
      self.state.execution_failure = UnscoredExecutionError(
          error_kind="malformed",
          phase="model_call",
          detail=self.state.model_execution_error,
          provider=provider if provider != "unknown" else None,
      )
      print(
          "Handled unscored model response error:"
          f" {self.state.model_execution_error}"
      )
    else:
      # The benchmark's explicit model-call budget is an ordinary evaluated
      # agent limit, not a provider/harness execution error.
      self.state.failure_disposition = None
      print(f"Handled expected agent abort: {self.state.model_execution_error}")
    return True

  def _model_call_gate(self):
    """Enforce the agent-neutral model-call cap between loop iterations."""
    try:
      self._model_call_budget.check()
    except ModelCallBudgetExceeded as e:
      self.state.model_execution_error = str(e)
      print(f"Handled model-call budget over: {e}")
      return e
    return None

  def _account_action_step(self, response, context: str) -> bool:
    """Account one completed step and report whether it exceeded the cap."""
    budget = getattr(self, "_model_call_budget", None)
    if budget is None:
      return False
    # LLM-agent calls are exactly one invocation by construction. Harness
    # steps may contain many invocations; the mere presence of a
    # `model_calls` key does not say whether it came from exact native
    # enumeration or a watchdog/tool-call lower bound. Consume only the
    # adapter's explicit provenance bit. Preserve incompleteness cumulatively
    # over MT turns.
    agent_type = getattr(self.config, "agent_type", "")
    step_returned = bool(getattr(self, "_last_action_step_completed", True))
    step_count_complete = step_returned
    if agent_type == "end_user_harness_agent":
      # Native recovery after an abort can enumerate every persisted call but
      # cannot exclude a generation that died before persistence. Adapter
      # provenance is authoritative only when the step returned normally or
      # the adapter proves that execution failed before the provider started.
      # The harness resets usage at that boundary, so explicit exact zero is the
      # one safe abort exception; nonzero abort recovery remains a lower bound.
      step_count_complete = self._model_call_count_is_complete(response) and (
          step_returned or self._model_calls_from_response(response) == 0
      )
    self._model_call_budget_evidence_complete = bool(
        getattr(self, "_model_call_budget_evidence_complete", True)
        and step_count_complete
    )
    step_model_calls = self._model_calls_from_response(response)
    if agent_type == "end_user_harness_agent" and not step_count_complete:
      # An aborted harness step has no outer response wrapper, but it may have
      # appended reconciled native turns before raising. Conversely, the
      # adapter may observe a provider call that died before native persistence.
      # Keep the stronger lower bound from these independent trusted channels.
      # A normally returned but incompletely enumerated step proves at least
      # one model invocation occurred; an aborted exact-zero preflight does not.
      step_model_calls = max(
          step_model_calls,
          int(getattr(self, "_last_harness_history_model_call_delta", 0) or 0),
          int(step_returned),
      )
    budget.add(step_model_calls)
    # Terminal-cause precedence: accounting an already handled abort must not
    # replace its typed provider/security/deadline cause with a post-hoc cap.
    # A cap that actually terminated the adapter arrives as the existing
    # model-cap exception from its watchdog.
    if self.state.model_execution_error is not None:
      return False
    if not budget.over():
      return False
    self.state.model_execution_error = budget.reason()
    print(f"Handled model-call budget over ({context}): {budget.reason()}")
    return True

  def _finish_with_final_assertions(self, final_assertion_cells) -> None:
    """Apply the shared model-cap and final-assertion completion policy."""
    error_text = str(self.state.model_execution_error or "")
    typed_unscored = (
        self.state.failure_disposition is not None
        or self.state.execution_failure is not None
    )
    if typed_unscored or "model-call budget exceeded" in error_text:
      print(
          "Skipping final assertions: the action turn already has a terminal"
          " unscored outcome or exceeded the model-call cap."
      )
      return
    with timing.time_phase("final_assertions"):
      self._run_final_assertion_check(final_assertion_cells, evaluation_data)

  def run_evaluation(
      self,
      model: str,
      agent_type: str = "bare_harness_agent",
  ):
    """Main method to run the complete evaluation process."""
    original_working_directory = os.getcwd()

    # Liveness watchdog: aborts the run if no progress signal (LLM/tool return,
    # phase transition) arrives for WATCHDOG_INACTIVITY_THRESHOLD seconds.
    # Opt-in and Linux-only — a no-op otherwise (see utils/watchdog.start), so
    # single-run/local behavior is unchanged. The TimeoutError it raises is
    # handled by the except below.
    watchdog_active = watchdog.start(WATCHDOG_INACTIVITY_THRESHOLD)

    try:
      # Setup
      with timing.time_phase("setup"):
        (
            final_assertion_cells,
            modules,
            is_cursor_sample,
            developer_instruction_text,
            global_context_variables,
        ) = self.setup_evaluation(model, agent_type=agent_type)

      # Replay-only tasks provide only a model-authored conversation, not an
      # adapter-owned sequence proving which mutating calls reached MultiVerse
      # and in what order. Running assertions on an empty or partial
      # reconstruction can publish a fabricated score. The input stays
      # loadable, but it is never scored without a certified replay envelope.
      if self.replay_only:
        raise UnscoredExecutionError(
            error_kind="replay_mode_uncertified",
            phase="replay",
            detail="replay-only execution lacks a trusted mutation envelope",
        )

      # The mutable process-level record is reused by the one-task worker.
      # Reset the final snapshot for this run and make its module boundary
      # available to the assertion completion path.
      self._evaluation_modules = tuple(modules)
      evaluation_data["final_db_state"] = None

      self.state.start_time = timer()

      # Save initial DB state
      # ALWAYS capture initial DB state BEFORE initialize_chat_history

      initial_state = self._capture_db_state(modules, "initial")
      evaluation_data["initial_db_state"] = copy.deepcopy(initial_state)

      # Initialize from conversation history if provided (works for both ST and MT)
      if self.initial_conversation_history:
        self._initialize_from_conversation_history(modules)
      # Normal initialization (only if not replaying from history)
      elif self.is_multiturn_sample:
        self.initialize_user_simulation_agent_interaction(
            self.MT_configuration["user_agent_system_instruction"],
            self.MT_configuration["formatted_user_agent_initial_prompt"],
        )
      else:
        self.initialize_chat_history(
            self.ST_configuration["initial_prompt"],
            model,
            is_cursor_sample,
            developer_instruction_text,
            global_context_variables=global_context_variables,
            modules=modules,
        )

      # A resumed prefix already consumed model calls, but it must not consume
      # the new process's model-call cap a second time. Retain a publication-
      # only baseline so the final result reports the full trajectory while
      # the live budget below governs only newly executed calls. The harness
      # baseline is best-effort: semantic projections are normalized and each
      # untagged entry counts as one step.
      self._model_call_publication_baseline = 0
      if self.initial_conversation_history:
        baseline_history = messages_to_dict(self.state.conversation_history)
        self._model_call_publication_baseline = (
            resumed_model_call_publication_baseline(
                agent_type, baseline_history
            )
        )

      # Execute main program loop. Replay-only inputs are rejected above until
      # MultiVerse has a certified execution envelope.
      if self.is_multiturn_sample:
        with timing.time_phase("agent_loop"):
          self.execute_program_loop_for_MT(
              self.MT_configuration["additional_data"],
              final_assertion_cells,
              developer_instruction_text,
              global_context_variables,
          )
      else:
        with timing.time_phase("agent_loop"):
          self.execute_program_loop_for_ST(final_assertion_cells)

      # Model-call-cap exits can skip the assertion helper above. The final DB
      # snapshot is still ineligible until the secured harness is terminally
      # sealed; this call is idempotent when assertions already sealed it.
      if isinstance(self.agent, EndUserHarnessAgent):
        self._seal_harness_inference(evaluation_data)

      self.state.end_time = timer()
      print(timing.summary())

      # Capture the agent's final response so the golden-answer (inspection)
      # verifier can run in the post-hoc evaluation phase on the verifier model.
      evaluation_data["final_response_text"] = (
          self._extract_final_response_text()
      )

      # Finalize the record. The evaluation worker owns the inference write.
      self.finalize_execution_record()

      # number_of_tool_calls is derived from the conversation history — the
      # single source of truth — for the same reason the execution record's
      # `tool_call_results` are
      # derived there: it stays consistent with the logged trajectory by
      # construction, and remains correct when a harness step() raised on a
      # timeout, watchdog abort, or infrastructure error.
      serialized_history = messages_to_dict(self.state.conversation_history)
      steps_count, tool_call_count = step_and_tool_call_counts_from_history(
          serialized_history
      )
      # number_of_model_calls is the *enforced* unit: cumulative model
      # invocations accumulated into the ModelCallBudget during the loop (one
      # per LLM-agent call; the real internal count for harness step()s).
      # This is the agent-neutral count the model-call budget checked. Canonical
      # history is not an equivalent counter: reconciliation may split one
      # native generation containing a parallel tool batch into several `ai`
      # messages. A completed adapter step with an explicit count is therefore
      # authoritative. Incomplete harness steps merge their adapter and
      # appended-history lower bounds when they are accounted, so publication
      # can trust the same accumulated budget without reinterpreting the whole
      # mixed history here.
      sb = getattr(self, "_model_call_budget", None)
      history_model_call_count = (
          harness_model_call_count_from_history(serialized_history)
          if agent_type == "end_user_harness_agent"
          else steps_count
      )
      evaluation_data["number_of_model_calls"] = resolve_number_of_model_calls(
          (
              None
              if sb is None
              else int(
                  getattr(self, "_model_call_publication_baseline", 0) or 0
              )
              + sb.used
          ),
          history_model_call_count,
      )
      evaluation_data["number_of_tool_calls"] = tool_call_count
      # Tokens of the agent under evaluation only: the user simulator and the
      # verifiers are not part of the history. The user simulator's have a
      # field of their own; the verifiers' are added when the task is scored.
      evaluation_data["agent_token_usage"] = agent_token_usage_from_history(
          serialized_history
      )
      evaluation_data["user_simulator_token_usage"] = token_usage_of_calls(
          self.state.user_simulator_usages
      )

      # Recorded for every agent type so a finished result can be audited
      # for placement without re-running it.
      evaluation_data["developer_instruction_placement"] = (
          developer_instruction_placement()
      )
      # A request that runs past this limit ends the case as skipped, so the
      # limit a case ran under is part of what a reader needs to compare runs.
      evaluation_data["model_call_timeout_seconds"] = LLM_CALL_TIMEOUT_SECONDS

      # Harness runs: publish the developer-instruction delivery evidence.
      injection_evidence = getattr(
          self.agent, "developer_instruction_injection", None
      )
      if callable(injection_evidence):
        evaluation_data["developer_instruction_injection"] = (
            injection_evidence()
        )

      # Conversation turns: ST is single-turn by construction (1); MT counts
      # the action-agent turns accumulated in the loop.
      evaluation_data["number_of_turns"] = (
          self.state.turns if self.is_multiturn_sample else 1
      )

      # Wall-clock minutes spent in user-sim/action-agent work. This is a
      # measurement only and excludes assertion/inspection/rubric evaluation.
      agent_timer = getattr(self, "_agent_timer", None)
      if agent_timer is not None:
        evaluation_data["time_taken_minutes"] = round(
            agent_timer.elapsed / 60, 2
        )
      elif self.state.start_time and self.state.end_time:
        evaluation_data["time_taken_minutes"] = round(
            (self.state.end_time - self.state.start_time) / 60, 2
        )
      else:
        evaluation_data["time_taken_minutes"] = None

      # Model-call-cap exits deliberately skip assertions. In that path no
      # pre-assertion helper ran, so capture after the terminal seal here.
      # Ordinary and replay runs reuse the snapshot frozen before assertions.
      self._freeze_final_db_state(evaluation_data)

      # Only mark as skipped when trusted code supplies a typed infrastructure
      # or security disposition. Liveness deadlines are transient infra and
      # retriable; the model-call cap remains a scored agent failure.
      #
      # `termination_reason` records HOW the run ended, orthogonal to
      # pass/fail and kept separate from `skipped` (which stays infra-only).
      # Budget exhaustion is a real agent failure, so it gets its own
      # reason rather than being folded into `skipped`.
      if not self.state.model_execution_error:
        if not self.replay_only and is_empty_final_response(
            evaluation_data.get("final_response_text")
        ):
          if self._final_response_has_normal_terminal_outcome():
            # A source-owned normal terminal record proves that the model turn
            # completed and simply produced no usable answer. That is an
            # ordinary malformed model outcome, not missing execution evidence.
            evaluation_data["termination_error"] = (
                "source-owned normal model termination produced an empty"
                " final response"
            )
            evaluation_data["termination_reason"] = "malformed"
          else:
            # Without a normal source record, empty remains ambiguous between
            # a silent model turn and a dropped/flattened harness error.
            evaluation_data["termination_error"] = (
                "run terminated without error but produced an empty final"
                " response without a normal source terminal record"
            )
            provider = get_provider_for_model_ref(self.config.model_name)
            self.state.execution_failure = UnscoredExecutionError(
                error_kind="empty_final_response",
                phase="model_call",
                detail=evaluation_data["termination_error"],
                provider=provider if provider != "unknown" else None,
            )
            evaluation_data["termination_reason"] = "unresolved"
        else:
          evaluation_data["termination_reason"] = "completed"
      else:
        err_text = str(self.state.model_execution_error)
        # Persist the triggering error alongside the reason: without it
        # there is no way to audit how a non-completed sample was
        # classified.
        evaluation_data["termination_error"] = err_text
        disposition = self.state.failure_disposition
        if isinstance(disposition, dict):
          evaluation_data["failure_disposition"] = copy.deepcopy(disposition)
          evaluation_data["skipped"] = True
          evaluation_data["skip_kind"] = disposition.get(
              "disposition", "transient_infra"
          )
          evaluation_data["skip_reason"] = err_text
          evaluation_data["termination_reason"] = evaluation_data["skip_kind"]
          disposition_exception = self.state.failure_disposition_exception
          if isinstance(disposition_exception, HarnessSecurityError):
            evaluation_data["security_diagnostic"] = (
                disposition_exception.diagnostic_record()
            )
        elif self.state.execution_failure is not None:
          evaluation_data["termination_reason"] = "unresolved"
        elif "model-call budget exceeded" in err_text:
          evaluation_data["termination_reason"] = "model_call_budget"
        elif termination_reason_from_error_text(err_text):
          # Malformed tool-call JSON / context-window overflow: real agent
          # failures (scored), each with its own reason, not infra skips.
          # (Provider moderation rejections land in the final else ->
          # "malformed", with the raw message preserved in termination_error.)
          evaluation_data["termination_reason"] = (
              termination_reason_from_error_text(err_text)
          )
        else:
          evaluation_data["termination_reason"] = "malformed"
      if self.state.execution_failure is not None:
        raise self.state.execution_failure
      return ExecutionRecord(evaluation_data)
    except watchdog.WatchdogTimeout as e:
      recorded_terminal = (
          self.state.execution_failure
          or self.state.failure_disposition_exception
      )
      if recorded_terminal is not None and recorded_terminal is not e:
        print(
            "Evaluation watchdog fired after a typed terminal outcome;"
            " preserving the first cause"
        )
        if recorded_terminal.__cause__ is not None:
          raise recorded_terminal
        raise recorded_terminal from e
      print(f"Evaluation liveness watchdog fired: {e}")
      raise TransientInfrastructureError(
          error_kind="inactivity_watchdog",
          phase="evaluation",
          detail=str(e),
      ) from e
    except Exception as e:
      recorded_terminal = (
          self.state.execution_failure
          or self.state.failure_disposition_exception
      )
      if isinstance(e, HarnessSecurityError):
        # The terminal seal is the one post-loop check allowed to supersede an
        # earlier outcome: it proves the execution evidence is not trustworthy.
        raise
      if recorded_terminal is not None and recorded_terminal is not e:
        print(
            "Post-loop processing failed after a typed terminal outcome;"
            " preserving the first cause"
        )
        if recorded_terminal.__cause__ is not None:
          raise recorded_terminal
        raise recorded_terminal from e
      print(f"Evaluation failed with error: {e}")
      raise
    finally:
      if watchdog_active:
        watchdog.stop()
      # Task setup moves relative connector outputs into the confined scratch
      # root. The evaluation owns that process-wide cwd change and must return
      # it when invoked from a reusable worker, test process, or library call.
      if os.getcwd() != original_working_directory:
        os.chdir(original_working_directory)


def start_evaluation(
    dataset: str,
    action_model: str,
    user_simulator_model: str,
    agent_type: str = "bare_harness_agent",
):
  """Starts the evaluation process for a given dataset and model configuration."""
  print(
      f"Starting evaluation with action model: {action_model}, user simulator"
      f" model: {user_simulator_model}"
  )
  evaluator = EvaluationOrchestrator(
      EvaluationConfig(action_model, agent_type), dataset, user_simulator_model
  )
  return evaluator.run_evaluation(
      action_model,
      agent_type=agent_type,
  )
