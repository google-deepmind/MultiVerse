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

"""Execute recorded gold tool calls through the normal MultiVerse dispatcher.

Gold replay is separate from resuming model histories. It preserves ordered
calls, checks call/response pairing and executable schemas, and binds IDs from
live responses while protecting values already present in the initial state.
It reports execution divergence separately from assertion failures. Successful
structured responses are not exhaustively compared for semantic equality.
"""

import ast
import dataclasses
import re
from typing import Any
from typing import Dict
from typing import FrozenSet
from typing import List
from typing import Optional
from typing import Sequence
from typing import Set
from typing import Tuple

from multiverse.exceptions import UnscoredExecutionError
from multiverse.execution.connector_registry import loaded_connector_modules
from multiverse.utils import model_utils as _current_model_utils
from multiverse.utils.model_utils import execute_func

# The three inspection/name helpers below are local to this module. Execution
# uses the runtime's execute_func, including its typed/security boundaries.
EXECUTION_ERROR_PREFIX = "An error occurred while executing the function:"


def resolve_tool_name(full_function_name, modules):
  for module in sorted(modules, key=len, reverse=True):
    prefix = f"{module}_"
    if full_function_name.startswith(prefix):
      return module, full_function_name[len(prefix) :]
  return "", ""


def tool_arg_coercion_is_live(module_name, function_name):
  return bool(
      _current_model_utils._HAS_TOOL_SERVING
      and _current_model_utils._tool_params(module_name, function_name)
      is not None
  )


__all__ = [
    "GoldCall",
    "GoldCallDivergence",
    "GoldCallResult",
    "GOLD_REPLAY_PHASE",
    "IdentifierLedger",
    "IdentifierSubstitution",
    "RefusedBinding",
    "armed_ledger",
    "assert_replay_faithful",
    "divergent_results",
    "gold_call_batches",
    "learn_identifier_bindings",
    "ledger_for_initial_state",
    "protected_initial_values",
    "rebind_arguments",
    "refused_binding_records",
    "replay_gold_batch",
    "replay_gold_batches",
    "replay_guard_record",
    "resolve_tool_name",
    "substitution_records",
    "verify_gold_execution_environment",
]

# Every failure raised here is an infrastructure/data fault, never a benchmark
# verdict, so they all carry this phase on their typed unscored error.
GOLD_REPLAY_PHASE = "gold_replay"

# The kinds of a gold step. Exactly one is present per step.
_STEP_KINDS = (
    "text",
    "code",
    "thought",
    "function_call",
    "function_call_response",
)

# --- Server-minted identifier recognition -----------------------------------
# A value is only rebound when the same field of the same call returned a
# different value live, so these patterns decide what may be treated as an
# identifier at all, never what is "probably" one.
_UUID_PATTERN = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}"
    r"-[0-9a-fA-F]{12}$"
)
# Opaque handles: the 44-char base64url token ``generate_document_id`` mints,
# and anything else of that shape. Requiring a digit AND a letter keeps
# ordinary vocabulary ("unfulfilled", "in_progress") out.
_OPAQUE_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
# ``id``, ``fileId``, ``document_id``, ``parent_id`` — but never ``valid``,
# ``paid`` or ``hybrid``.
_IDENTIFIER_KEY_PATTERN = re.compile(r"(?:^|[_\-.])id$|[a-z0-9]Id$|[a-z0-9]ID$")
# A short identifier-keyed value still has to look like a handle rather than a
# sentence or an address.
_HANDLE_VALUE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:#@=+/-]{3,127}$")
# Only tokens at least this long are substituted inside a longer string; an
# exact whole-value match is accepted at any recognized length.
_EMBEDDED_TOKEN_MIN_LENGTH = 16
# A gold trajectory cannot legitimately mint more identifiers than this; the cap
# stops a pathological response from turning rebinding into a memory sink.
_MAX_IDENTIFIER_BINDINGS = 2048
# Refusals are published in every task record, so they are bounded too. A
# gold trajectory that refuses this many distinct pairs has a systematic problem
# that the first few hundred entries already document.
_MAX_REFUSAL_RECORDS = 256
# No identifier is longer than this, so the protected set built from the task's
# initial database state never has to hold a document body.
_MAX_PROTECTED_VALUE_LENGTH = 128
# Characters of surrounding text kept on either side of an identifier that was
# substituted inside a longer string, so a reviewer can see where it sat.
_CONTEXT_WINDOW = 40


@dataclasses.dataclass(frozen=True)
class GoldCall:
  """One recorded tool call from a gold trajectory.

  Attributes:
    name: Fully qualified tool name, e.g. ``gridwell_mail_list_messages``.
    arguments: Recorded arguments, exactly as annotated. Numbers are floats
      here; coercion belongs to ``execute_func`` and must not happen earlier.
    batch_index: Index of the model turn (batch) this call belongs to.
    call_index: Position of this call inside its batch.
    recorded_response: The annotated observation for this call, a stringified
      Python repr (parse with ``ast.literal_eval``, never ``json.loads``). It
      is the reference the live result is checked against.
    recorded_response_name: Tool name carried by the positionally paired
      response step. Usually equal to ``name``; one MT sample has a rotated
      response run, so this is reported rather than enforced.
  """

  name: str
  arguments: Dict[str, Any]
  batch_index: int
  call_index: int
  recorded_response: Optional[str] = None
  recorded_response_name: Optional[str] = None
  recorded_response_source_index: Optional[int] = None
  recorded_response_pairing_method: str = "positional_names_match"

  @property
  def tool_call_id(self) -> str:
    """Deterministic id, so a replayed gold trajectory is byte-reproducible."""
    return f"gold_{self.batch_index}_{self.call_index}"


@dataclasses.dataclass(frozen=True)
class GoldCallDivergence:
  """A replayed call whose live outcome contradicts its recorded observation.

  Attributes:
    kind: Machine-readable reason, used as the typed error's ``error_kind``.
    detail: One human-readable line naming the call and what differed.
  """

  kind: str
  detail: str


@dataclasses.dataclass(frozen=True)
class IdentifierSubstitution:
  """One recorded -> live identifier written into a replayed call's arguments.

  Attributes:
    path: Where in the arguments it was written, e.g. ``requests[0].fileId``.
      A rewritten mapping key carries the ``(key)`` suffix.
    recorded: The annotation-time value that was replaced.
    live: The value this run minted, written in its place.
    context: A bounded snippet of the surrounding text when the identifier was
      embedded in a longer string; None when the whole value was the id.
  """

  path: str
  recorded: str
  live: str
  context: Optional[str] = None


@dataclasses.dataclass(frozen=True)
class RefusedBinding:
  """A recorded -> live pair the aligner declined to learn, and why.

  A refusal is never silent: it is the difference between "this gold
  trajectory minted nothing" and "this gold trajectory tried to rewrite a value
  that was never stale", which are opposite conclusions for an operator reading
  the record.
  That is only true while the record stays *legible*, which is why a pair the
  reordering heuristic rejects is not one of these: it is not a candidate mint
  at all, and publishing one per reordered list element would bury the genuine
  refusals (same-task list reorderings far outnumber them).

  Attributes:
    path: Where in the recorded observation the pair was aligned.
    recorded: The annotation-time value that would have been the binding's key.
    live: The value this run minted, which would have replaced it.
    reason: Machine-readable refusal kind (``initial_state_value``,
      ``binding_cap_reached``, ``refusal_cap_reached``).
    detail: One human-readable line naming the reason.
  """

  path: str
  recorded: str
  live: str
  reason: str
  detail: str


@dataclasses.dataclass
class IdentifierLedger:
  """Gold-trajectory-wide identifier substitutions, and the ones refused.

  One ledger is shared by every batch of a gold trajectory: an id minted by
  batch 3 is available to batch 11, and a pair refused in batch 3 is refused
  once rather than at every later call that would have reused it.

  Attributes:
    protected_values: Every scalar the task's INITIAL database state already
      contained (see :func:`protected_initial_values`). A recorded value in
      this set is by construction not stale and is never learned.
    guard_armed: Whether an initial snapshot was actually supplied. An empty
      ``protected_values`` is ambiguous on its own -- a task with an empty
      initial state and a run that was never handed one produce the same set --
      and a guard whose disarmed state is indistinguishable from its clean
      state is not auditable, so armedness is carried explicitly and published.
    bindings: Learned ``recorded id -> live id``, applied to later arguments.
    refusals: Every pair declined, in the order they were seen, deduplicated by
      ``(recorded, live)`` and bounded by ``_MAX_REFUSAL_RECORDS``.
  """

  protected_values: FrozenSet[str] = frozenset()
  guard_armed: bool = False
  bindings: Dict[str, str] = dataclasses.field(default_factory=dict)
  typed_bindings: Dict[str, Dict[str, str]] = dataclasses.field(
      default_factory=dict
  )
  typed_binding_records: List[Dict[str, Any]] = dataclasses.field(
      default_factory=list
  )
  refusals: List[RefusedBinding] = dataclasses.field(default_factory=list)
  _refused_pairs: Set[Tuple[str, str]] = dataclasses.field(
      default_factory=set, repr=False
  )
  _refusal_cap_recorded: bool = dataclasses.field(default=False, repr=False)

  def refuse(
      self, path: str, recorded: str, live: str, reason: str, detail: str
  ) -> None:
    """Record one declined binding, at most once per ``(recorded, live)``.

    Past ``_MAX_REFUSAL_RECORDS`` distinct pairs the list stops growing and one
    final ``refusal_cap_reached`` entry says so, so a pathological gold
    trajectory cannot inflate every consumer of the published record without
    trace.
    """
    if (recorded, live) in self._refused_pairs:
      return
    self._refused_pairs.add((recorded, live))
    if len(self.refusals) >= _MAX_REFUSAL_RECORDS:
      if self._refusal_cap_recorded:
        return
      self._refusal_cap_recorded = True
      reason = "refusal_cap_reached"
      detail = (
          f"refused {recorded!r} -> {live!r} at {path or '<result>'}: the"
          " gold trajectory already recorded"
          f" {_MAX_REFUSAL_RECORDS} refusals, so the ones after it are declined"
          " but not listed"
      )
    self.refusals.append(
        RefusedBinding(
            path=path,
            recorded=recorded,
            live=live,
            reason=reason,
            detail=detail,
        )
    )


@dataclasses.dataclass(frozen=True)
class GoldCallResult:
  """The live outcome of replaying one :class:`GoldCall`.

  Attributes:
    call: The recorded call this result belongs to.
    module: Connector module the call resolved to.
    function: Connector function the call resolved to.
    arguments: The arguments actually executed. Equal to ``call.arguments``
      unless a server-minted identifier was rebound to its live value.
    result: Whatever ``execute_func`` returned, including its model-facing
      error string.
    divergence: Set when the live outcome contradicts the recorded
      observation, which makes the whole replay unscored.
    substitutions: Every identifier this call's arguments were rebound onto,
      with the argument path it was written at. Empty when the recorded
      arguments executed byte-identical.
    refused_bindings: Every pair this call's observation would have taught but
      that was declined, first seen here.
    guard_armed: Whether the never-stale invariant was enforced for this
      replay, i.e. whether the ledger was built from a real initial snapshot.
      Carried per call so the published record proves it instead of leaving a
      disarmed run byte-identical to a clean one.
    protected_value_count: How many distinct scalars that snapshot held. An
      armed guard over a suspiciously small snapshot is visible here.
  """

  call: GoldCall
  module: str
  function: str
  arguments: Dict[str, Any]
  result: Any
  divergence: Optional[GoldCallDivergence] = None
  substitutions: Tuple[IdentifierSubstitution, ...] = ()
  refused_bindings: Tuple[RefusedBinding, ...] = ()
  guard_armed: bool = False
  protected_value_count: int = 0


def _fail(error_kind: str, detail: str) -> UnscoredExecutionError:
  """Build the typed unscored error used for every fault in this module."""
  return UnscoredExecutionError(
      error_kind=error_kind, phase=GOLD_REPLAY_PHASE, detail=detail
  )


def _step_kind(step: Any) -> Optional[str]:
  """Return the kind of one gold step, or None."""
  if not isinstance(step, dict):
    return None
  for kind in _STEP_KINDS:
    if kind in step:
      return kind
  return None


def _gold_trajectory(sample: Any) -> Dict[str, Any]:
  """Return the sample's single gold trajectory, or raise a typed error."""
  if not isinstance(sample, dict):
    raise _fail("gold_sample_invalid", "sample is not a task mapping")
  gold_trajectories = sample.get("gold_trajectories")
  if not isinstance(gold_trajectories, (list, tuple)) or not gold_trajectories:
    raise _fail(
        "gold_trajectory_missing",
        "sample carries no gold trajectory to replay",
    )
  gold_trajectory = gold_trajectories[0]
  if not isinstance(gold_trajectory, dict):
    raise _fail(
        "gold_trajectory_invalid", "gold trajectory is not a step record"
    )
  return gold_trajectory


def _call_arguments(call: Dict[str, Any], where: str) -> Dict[str, Any]:
  """Normalize one recorded call's arguments WITHOUT coercing their types.

  Type coercion (notably a recorded float ``10.0`` for a parameter a connector
  declares as ``int``) is ``execute_func``'s job, so that the oracle and the
  harness hand the connector byte-identical kwargs. Only the
  string-encoded form is decoded here.
  """
  arguments = call.get("arguments")
  if arguments is None:
    return {}
  if isinstance(arguments, str):
    try:
      arguments = ast.literal_eval(arguments)
    except (SyntaxError, ValueError) as error:
      raise _fail(
          "gold_call_arguments_invalid",
          f"{where} carries unparseable string arguments",
      ) from error
  if not isinstance(arguments, dict):
    raise _fail(
        "gold_call_arguments_invalid",
        f"{where} arguments are {type(arguments).__name__}, not an object",
    )
  return dict(arguments)


def _recorded_response_text(response: Dict[str, Any]) -> Optional[str]:
  """Extract the annotated observation payload from a response step."""
  arguments = response.get("arguments")
  if isinstance(arguments, dict):
    result = arguments.get("result")
    if isinstance(result, str):
      return result
  return None


def pair_gold_responses(calls, responses, batch_index):
  """Match only a provably unique name permutation; never reorder calls.

  Matching positional names retain their recorded ordering. If names differ,
  both runs must have distinct nonempty names and the same exact name set.
  Repeated names cannot resolve a mismatched permutation without call IDs,
  which the source data does not carry, so that case fails closed.
  """
  if len(calls) != len(responses):
    raise _fail(
        "gold_batch_unpaired",
        f"gold batch {batch_index} has unequal call/response counts",
    )
  if any(not isinstance(item, dict) for item in [*calls, *responses]):
    raise _fail(
        "gold_step_invalid",
        f"gold batch {batch_index} has a non-mapping call/response",
    )
  call_names = [item.get("name") for item in calls]
  response_names = [item.get("name") for item in responses]
  if not all(
      isinstance(name, str) and name for name in [*call_names, *response_names]
  ):
    raise _fail(
        "gold_batch_response_names_missing",
        f"gold batch {batch_index} has unnamed calls/responses",
    )
  if call_names == response_names:
    return list(responses), list(range(len(calls))), "positional_names_match"
  if len(set(call_names)) != len(call_names) or len(set(response_names)) != len(
      response_names
  ):
    raise _fail(
        "gold_batch_response_pairing_ambiguous",
        f"gold batch {batch_index} has mismatched order and repeated tool"
        " names; source has no call IDs",
    )
  if set(call_names) != set(response_names):
    raise _fail(
        "gold_batch_response_names_mismatch",
        f"gold batch {batch_index} call and response name sets differ",
    )
  positions = {name: index for index, name in enumerate(response_names)}
  permutation = [positions[name] for name in call_names]
  return (
      [responses[index] for index in permutation],
      permutation,
      "unique_tool_name_permutation",
  )


def gold_call_batches(sample: Dict[str, Any]) -> List[List[GoldCall]]:
  """Group a sample's gold trajectory into per-model-turn call batches.

  Walks ``gold_trajectories[0].steps`` by grouping contiguous calls:
  a contiguous run of ``function_call`` steps is one model turn, and the
  contiguous run of ``function_call_response`` steps that immediately follows
  supplies that turn's observations, paired positionally. Non-call steps
  (``text``/``thought``/``code``, including MT user turns) are skipped.

  Args:
    sample: One parsed benchmark task.

  Returns:
    The batches in gold trajectory order; each batch holds at least one
    :class:`GoldCall`.

  Raises:
    UnscoredExecutionError: The sample has no gold trajectory, its trajectory
      contains no tool call, a batch's response run does not positionally match
      its call run, or a recorded call is unusable. Every one of these is an
      unscored data/infrastructure fault, never a benchmark verdict.
  """
  gold_trajectory = _gold_trajectory(sample)
  steps = gold_trajectory.get("steps") or []
  if not isinstance(steps, (list, tuple)):
    raise _fail(
        "gold_trajectory_invalid", "gold trajectory steps are not a list"
    )

  batches: List[List[GoldCall]] = []
  index = 0
  while index < len(steps):
    kind = _step_kind(steps[index])
    if kind in (None, "code", "function_call_response"):
      raise _fail(
          "gold_step_unsupported",
          f"step {index}: standalone {kind!r} cannot be replayed as a tool"
          " call",
      )
    if kind != "function_call":
      index += 1
      continue

    calls = []
    while index < len(steps) and _step_kind(steps[index]) == "function_call":
      calls.append(steps[index]["function_call"])
      index += 1
    responses = []
    while (
        index < len(steps)
        and _step_kind(steps[index]) == "function_call_response"
    ):
      responses.append(steps[index]["function_call_response"])
      index += 1

    batch_index = len(batches)
    if len(responses) != len(calls):
      raise _fail(
          "gold_batch_unpaired",
          f"gold batch {batch_index} has {len(calls)} calls but"
          f" {len(responses)} responses",
      )

    paired_responses, response_permutation, pairing_method = (
        pair_gold_responses(calls, responses, batch_index)
    )
    if pairing_method == "unique_tool_name_permutation":
      print(
          f"Gold response pairing batch {batch_index}: original response"
          f" indices {response_permutation}; tool-call order unchanged"
      )
    batch = []
    for call_index, (call, response) in enumerate(zip(calls, paired_responses)):
      where = f"gold call {batch_index}.{call_index}"
      if not isinstance(call, dict) or not isinstance(response, dict):
        raise _fail("gold_step_invalid", f"{where} is not a call record")
      name = call.get("name")
      if not isinstance(name, str) or not name:
        raise _fail("gold_call_unnamed", f"{where} has no tool name")
      batch.append(
          GoldCall(
              name=name,
              arguments=_call_arguments(call, where),
              batch_index=batch_index,
              call_index=call_index,
              recorded_response=_recorded_response_text(response),
              recorded_response_name=response.get("name"),
              recorded_response_source_index=response_permutation[call_index],
              recorded_response_pairing_method=pairing_method,
          )
      )
    batches.append(batch)

  if not batches:
    raise _fail(
        "gold_trajectory_without_calls",
        "gold trajectory contains no function_call step",
    )
  return batches


# ---------------------------------------------------------------------------
# Execution environment
# ---------------------------------------------------------------------------
def _contains_float(value: Any) -> bool:
  """True when a float is anywhere inside ``value``."""
  if isinstance(value, float):
    return True
  if isinstance(value, dict):
    return any(_contains_float(item) for item in value.values())
  if isinstance(value, (list, tuple)):
    return any(_contains_float(item) for item in value)
  return False


def _verify_call_executable(
    call: GoldCall, modules: Sequence[str]
) -> Tuple[str, str]:
  """Resolve one gold call and prove the environment can actually execute it.

  ``execute_func`` deliberately turns a missing attribute, an unloaded module
  and a connector-raised exception into *tool output* so a live agent can react
  to them. The oracle cannot react: a gold call that never ran would silently
  degrade the replay and the final assertion would be scored anyway. Every such
  condition is therefore checked before execution and raised as a typed
  unscored error.

  Args:
    call: The recorded call about to be replayed.
    modules: The task's connector modules, as prepared by task setup.

  Returns:
    ``(module_name, function_name)`` for the call.

  Raises:
    UnscoredExecutionError: The name does not resolve, the connector is not
      loaded, the connector does not publish the function, or the schema that
      makes ``coerce_tool_args`` work is unavailable for a call whose recorded
      arguments carry a float.
  """
  module_name, function_name = resolve_tool_name(call.name, modules)
  if not module_name or not function_name:
    raise _fail(
        "gold_tool_unresolved",
        f"gold tool {call.name} does not resolve against the task modules",
    )
  connector = loaded_connector_modules.get(module_name)
  if connector is None:
    raise _fail(
        "gold_connector_not_loaded",
        f"gold tool {call.name} needs connector {module_name}, which task"
        " setup did not load",
    )
  if not hasattr(connector, function_name):
    raise _fail(
        "gold_tool_missing_from_connector",
        f"gold tool {call.name} names {module_name}.{function_name}, which"
        " this API version does not publish",
    )
  if _contains_float(call.arguments) and not tool_arg_coercion_is_live(
      module_name, function_name
  ):
    raise _fail(
        "gold_tool_schema_unavailable",
        f"gold tool {call.name} carries float arguments but no committed"
        f" schema for {module_name}.{function_name} is readable, so"
        " coerce_tool_args is inert and the call would reach the connector"
        " with raw float arguments",
    )
  return module_name, function_name


def verify_gold_execution_environment(
    batches: Sequence[Sequence[GoldCall]], modules: Sequence[str]
) -> None:
  """Check every gold call is executable before any of them mutates state.

  Raises:
    UnscoredExecutionError: See :func:`_verify_call_executable`. Failing here
      leaves the environment untouched, so the fault is unambiguously an
      infrastructure one.
  """
  for batch in batches:
    for call in batch:
      _verify_call_executable(call, modules)


# ---------------------------------------------------------------------------
# Server-minted identifier rebinding
# ---------------------------------------------------------------------------
def _protected_scalar(value: Any) -> Optional[str]:
  """Stringify one snapshot leaf, or None when it cannot be an identifier."""
  if isinstance(value, bool) or value is None:
    return None
  if isinstance(value, str):
    text = value
  elif isinstance(value, (int, float)):
    text = str(value)
  else:
    return None
  if not text or len(text) > _MAX_PROTECTED_VALUE_LENGTH:
    return None
  return text


def protected_initial_values(db_state: Any) -> FrozenSet[str]:
  """Collect every scalar the task's initial database state already contains.

  "Stale" means "did not exist when the task started". A value that is already
  in the initial snapshot is therefore still valid at replay time, whatever
  shape it has, and must never be treated as an annotation-time id awaiting a
  live replacement. This set is what makes that check possible; it is built
  once per task from the snapshot the orchestrator captured before the replay,
  never by re-running any initialization code.

  Args:
    db_state: The initial snapshot, ``{module: minified_state}``, as
      ``EvaluationOrchestrator._capture_db_state(modules, "initial")`` returns
      it. None (or an unusable value) yields an empty set, which restores the
      pre-invariant behaviour rather than inventing protection.

  Returns:
    Stringified scalar leaves *and* mapping keys, bounded to the 128 characters
    an identifier may occupy. Keys count because simulated services routinely
    key a record by the record's own id.
  """
  if db_state is None:
    return frozenset()
  values: Set[str] = set()
  # Iterative: a minified snapshot can nest deeply enough to blow the recursion
  # limit, and losing the protected set would silently disable the guard.
  stack: List[Any] = [db_state]
  while stack:
    node = stack.pop()
    if isinstance(node, dict):
      for key, value in node.items():
        text = _protected_scalar(key)
        if text is not None:
          values.add(text)
        stack.append(value)
      continue
    if isinstance(node, (list, tuple, set, frozenset)):
      stack.extend(node)
      continue
    text = _protected_scalar(node)
    if text is not None:
      values.add(text)
  return frozenset(values)


def _looks_like_identifier(key: Optional[str], value: Any) -> bool:
  """True when ``value`` may be a server-minted identifier under ``key``."""
  if not isinstance(value, str) or not value or len(value) > 128:
    return False
  if any(character.isspace() for character in value):
    return False
  if _UUID_PATTERN.match(value):
    return True
  if (
      _OPAQUE_TOKEN_PATTERN.match(value)
      and any(character.isdigit() for character in value)
      and any(character.isalpha() for character in value)
  ):
    return True
  if key and _IDENTIFIER_KEY_PATTERN.search(key):
    return bool(_HANDLE_VALUE_PATTERN.match(value))
  return False


def _child_path(path: str, key: Any) -> str:
  """Extend a dotted audit path with one mapping key."""
  return f"{path}.{key}" if path else str(key)


def _learn_pair(
    recorded: Any,
    live: Any,
    ledger: IdentifierLedger,
    key: Optional[str],
    path: str,
    recorded_blob: str,
    live_blob: str,
) -> None:
  """Walk a recorded/live pair in lockstep, learning replaced identifiers."""
  if isinstance(recorded, dict) and isinstance(live, dict):
    for name, recorded_value in recorded.items():
      if name in live:
        _learn_pair(
            recorded_value,
            live[name],
            ledger,
            name if isinstance(name, str) else key,
            _child_path(path, name),
            recorded_blob,
            live_blob,
        )
    return
  if (
      isinstance(recorded, (list, tuple))
      and isinstance(live, (list, tuple))
      # Unequal lengths mean the two runs are not positionally comparable;
      # pairing them would learn a mapping between unrelated records.
      and len(recorded) == len(live)
  ):
    for index, (recorded_value, live_value) in enumerate(zip(recorded, live)):
      _learn_pair(
          recorded_value,
          live_value,
          ledger,
          key,
          f"{path}[{index}]",
          recorded_blob,
          live_blob,
      )
    return
  if not isinstance(recorded, str) or not isinstance(live, str):
    return
  if recorded == live:
    return
  if not _looks_like_identifier(key, recorded) or not _looks_like_identifier(
      key, live
  ):
    return
  # Reordering, not minting: if the recorded value exists somewhere in
  # the live payload (or vice versa), the two strings are different records
  # rather than the same record under a new id.
  #
  # Checked FIRST, and silently, even though the invariant below is the
  # stronger rule. A reordered pair is by construction two pre-existing
  # records, so the invariant would intercept every one of them and publish it
  # as a refusal. Same-task list permutations (``note_1 -> note_6``,
  # ``note_6 -> note_1``) are common enough to outnumber genuine refusals
  # many times over, which would hide a genuine refusal in the field whose
  # whole purpose is to make a blocked mint loud. Both orders decline the
  # pair; only this one keeps the audit record legible.
  if recorded in live_blob or live in recorded_blob:
    return
  # THE INVARIANT. "Stale" means "did not exist when the task started", so a
  # recorded value the task's initial database already holds cannot be stale,
  # whatever the alignment suggests. Learning it anyway would let the aligner
  # rewrite one live commit sha onto another and report PASS. The reordering
  # check above does NOT catch such a pair when the live commit listing does
  # not contain the recorded sha.
  if recorded in ledger.protected_values:
    ledger.refuse(
        path or "<result>",
        recorded,
        live,
        "initial_state_value",
        f"refused {recorded!r} -> {live!r} at {path or '<result>'}: the"
        " recorded value is in the task's initial database state, so it was"
        " never stale",
    )
    return
  existing = ledger.bindings.get(recorded)
  if existing is not None:
    if existing != live:
      raise _fail(
          "gold_identifier_binding_ambiguous",
          f"recorded identifier {recorded!r} already maps to {existing!r} but"
          f" another observation maps it to {live!r} at {path or '<result>'}",
      )
    return
  if len(ledger.bindings) >= _MAX_IDENTIFIER_BINDINGS:
    ledger.refuse(
        path or "<result>",
        recorded,
        live,
        "binding_cap_reached",
        f"refused {recorded!r} -> {live!r} at {path or '<result>'}: the"
        f" gold trajectory already learned {_MAX_IDENTIFIER_BINDINGS} bindings",
    )
    return
  ledger.bindings[recorded] = live


def learn_identifier_bindings(
    recorded_response: Optional[str],
    live_result: Any,
    ledger: IdentifierLedger,
) -> IdentifierLedger:
  """Learn annotation-time -> live identifier substitutions from one call.

  Identifier generation is seeded (``enable_deterministic_ids(seed=42)``), but
  a replay can neither realign the shared draw counter nor reproduce the raw
  UUID rendering that some recordings contain, so a create call returns an id
  the recorded gold trajectory has never seen. Aligning the two payloads field
  by field recovers exactly the substitutions a live agent would have made by
  reading the id out of the response — minus any whose recorded side the
  task's initial database state already contained, which are refused onto
  ``ledger.refusals``.

  Args:
    recorded_response: The annotated observation (a Python repr) or None.
    live_result: Whatever ``execute_func`` returned for the same call.
    ledger: Accumulated substitutions and refusals; updated in place.

  Returns:
    ``ledger``, for convenience.
  """
  recorded = _parse_recorded_response(recorded_response)
  if recorded is None:
    return ledger
  try:
    recorded_blob = repr(recorded)
    live_blob = repr(live_result)
  except Exception:  # noqa: BLE001 - a connector object may refuse repr
    return ledger
  _learn_pair(recorded, live_result, ledger, None, "", recorded_blob, live_blob)
  return ledger


def _context_snippet(text: str, token: str) -> str:
  """A bounded one-line view of where ``token`` sits inside ``text``."""
  start = text.find(token)
  if start < 0:
    return _snippet(text)
  begin = max(0, start - _CONTEXT_WINDOW)
  end = min(len(text), start + len(token) + _CONTEXT_WINDOW)
  body = " ".join(text[begin:end].split())
  prefix = "..." if begin > 0 else ""
  suffix = "..." if end < len(text) else ""
  return f"{prefix}{body}{suffix}"


def _rebind_text(
    text: str,
    bindings: Dict[str, str],
    path: str,
    applied: Optional[List[IdentifierSubstitution]],
) -> str:
  """Substitute learned identifiers in one string value, recording each one."""
  replacement = bindings.get(text)
  if replacement is not None:
    if applied is not None:
      applied.append(
          IdentifierSubstitution(path=path, recorded=text, live=replacement)
      )
    return replacement
  for recorded, live in bindings.items():
    if len(recorded) >= _EMBEDDED_TOKEN_MIN_LENGTH and recorded in text:
      if applied is not None:
        applied.append(
            IdentifierSubstitution(
                path=path,
                recorded=recorded,
                live=live,
                context=_context_snippet(text, recorded),
            )
        )
      text = text.replace(recorded, live)
  return text


def _rebind_value(
    value: Any,
    bindings: Dict[str, str],
    path: str,
    applied: Optional[List[IdentifierSubstitution]],
) -> Any:
  """Rewrite one argument node, threading its audit path through."""
  if isinstance(value, str):
    return _rebind_text(value, bindings, path or "<arguments>", applied)
  if isinstance(value, dict):
    rebound = {}
    for key, item in value.items():
      child = _child_path(path, key)
      new_key = (
          _rebind_text(key, bindings, f"{child} (key)", applied)
          if isinstance(key, str)
          else key
      )
      rebound[new_key] = _rebind_value(item, bindings, child, applied)
    return rebound
  if isinstance(value, list):
    return [
        _rebind_value(item, bindings, f"{path}[{index}]", applied)
        for index, item in enumerate(value)
    ]
  if isinstance(value, tuple):
    return tuple(
        _rebind_value(item, bindings, f"{path}[{index}]", applied)
        for index, item in enumerate(value)
    )
  return value


def rebind_arguments(
    arguments: Any,
    bindings: Dict[str, str],
    applied: Optional[List[IdentifierSubstitution]] = None,
) -> Any:
  """Rewrite recorded arguments with the identifiers this run actually minted.

  Args:
    arguments: One call's recorded arguments (any nesting).
    bindings: Substitutions learned from earlier calls of the same gold
      trajectory.
    applied: When given, every substitution actually written is appended to it
      with the argument path it landed at, so the caller can publish what was
      rewritten instead of only how many calls were.

  Returns:
    The arguments to execute. The input is returned unchanged when nothing was
    learned, so a gold trajectory without minted identifiers replays
    byte-identical recorded arguments.
  """
  if not bindings:
    return arguments
  return _rebind_value(arguments, bindings, "", applied)


# ---------------------------------------------------------------------------
# Divergence between the recorded observation and the live result
# ---------------------------------------------------------------------------
def _parse_recorded_response(recorded_response: Optional[str]) -> Optional[Any]:
  """Return the recorded observation as a structure, or None.

  Gold responses are stringified Python reprs, so ``ast.literal_eval`` is the
  only correct parser. Anything that is not a container (a plain sentence, an
  error string, a truncated repr) yields None: there is nothing to align or
  compare structurally.
  """
  if not isinstance(recorded_response, str) or not recorded_response:
    return None
  try:
    parsed = ast.literal_eval(recorded_response)
  except (SyntaxError, ValueError, MemoryError, RecursionError):
    return None
  return parsed if isinstance(parsed, (dict, list, tuple)) else None


def _is_execution_error_text(value: Any) -> bool:
  """True for ``execute_func``'s model-facing error string."""
  return isinstance(value, str) and value.startswith(EXECUTION_ERROR_PREFIX)


def _same_execution_error(live: Any, recorded: Any) -> bool:
  """True when a live error reproduces the recorded one, modulo whitespace.

  Only whitespace is normalized: an error that names a different object, a
  different field or a different reason must not compare equal, because that
  difference is the whole signal.
  """
  return " ".join(str(live).split()) == " ".join(str(recorded).split())


def _snippet(value: Any, limit: int = 200) -> str:
  """One-line, length-bounded rendering for an error detail."""
  text = " ".join(str(value).split())
  return text if len(text) <= limit else f"{text[:limit]}..."


def classify_call_divergence(
    call: GoldCall, result: Any, rebound: bool = False
) -> Optional[GoldCallDivergence]:
  """Report a replayed call whose live outcome contradicts the recorded one.

  ``execute_func`` returns rather than raises for an ordinary connector
  failure, and a connector may itself return an infrastructure message as
  ordinary output (a missing search credential, say). Either way the call did
  not do what the gold trajectory recorded it doing, so the replay certifies
  nothing and its assertion result must not be published as a verdict.

  A call whose recorded observation is an execution error must reproduce that
  error, modulo whitespace. A different error or a successful result changes
  the recorded execution path, whether or not arguments were rebound. A
  matching recorded error remains faithful even when identifiers were rebound.

  Args:
    call: The recorded call.
    result: Whatever ``execute_func`` returned for it.
    rebound: Whether at least one identifier was substituted into this call's
      arguments before it executed.

  Returns:
    The divergence, or None when the live outcome is consistent with gold.
  """
  recorded_text = call.recorded_response
  rebind_note = (
      " after its arguments were rebound onto this run's identifiers"
      if rebound
      else ""
  )
  if _is_execution_error_text(result):
    if _is_execution_error_text(recorded_text):
      if _same_execution_error(result, recorded_text):
        return None
      return GoldCallDivergence(
          kind=(
              "gold_rebound_call_failed"
              if rebound
              else "gold_call_error_diverged"
          ),
          detail=(
              f"{call.tool_call_id} {call.name} failed on replay with a"
              f" different error than gold recorded{rebind_note}, so the"
              f" recorded observation cannot certify it: {_snippet(result)}"
              f" (gold recorded: {_snippet(recorded_text)})"
          ),
      )
    return GoldCallDivergence(
        kind="gold_call_failed",
        detail=(
            f"{call.tool_call_id} {call.name} failed on replay{rebind_note}"
            f" while gold recorded a result: {_snippet(result)}"
        ),
    )
  if _is_execution_error_text(recorded_text):
    return GoldCallDivergence(
        kind="gold_call_result_diverged",
        detail=(
            f"{call.tool_call_id} {call.name} returned a non-error result on"
            f" replay{rebind_note} while gold recorded an execution error:"
            f" {_snippet(result)} (gold recorded: {_snippet(recorded_text)})"
        ),
    )
  if _parse_recorded_response(recorded_text) is not None and isinstance(
      result, str
  ):
    return GoldCallDivergence(
        kind="gold_call_result_diverged",
        detail=(
            f"{call.tool_call_id} {call.name} returned text where gold"
            f" recorded a structured result: {_snippet(result)}"
        ),
    )
  return None


def divergent_results(
    replayed: Sequence[Sequence[GoldCallResult]],
) -> List[GoldCallResult]:
  """Every replayed call whose live outcome contradicted its recording."""
  return [
      result
      for batch in replayed
      for result in batch
      if result.divergence is not None
  ]


def assert_replay_faithful(
    replayed: Sequence[Sequence[GoldCallResult]],
) -> None:
  """Refuse to score a replay in which some gold call did not do its job.

  Args:
    replayed: The per-batch results of :func:`replay_gold_batches`.

  Raises:
    UnscoredExecutionError: At least one call diverged. The error carries the
      first divergence's kind so the caller reports ERROR (unscored) — never
      PASS, and never the FAIL that gates a release, because a degraded replay
      says nothing about whether the task's gold path is still valid.
  """
  diverged = divergent_results(replayed)
  if not diverged:
    return
  shown = "; ".join(
      result.divergence.detail for result in diverged[:3] if result.divergence
  )
  more = "" if len(diverged) <= 3 else f" (+{len(diverged) - 3} more)"
  raise _fail(
      diverged[0].divergence.kind,
      f"{len(diverged)} gold call(s) diverged from their recorded"
      f" observations: {shown}{more}",
  )


# ---------------------------------------------------------------------------
# Replay
# ---------------------------------------------------------------------------
def ledger_for_initial_state(initial_db_state: Any) -> IdentifierLedger:
  """Build a gold trajectory ledger, recording whether its guard is armed.

  Args:
    initial_db_state: The pre-replay snapshot, or None when the caller has
      none. None disarms the never-stale invariant; it does not hide that.

  Returns:
    A ledger whose ``guard_armed`` says which of the two happened, so a replay
    that could not enforce the invariant is never mistaken for one that
    enforced it and found nothing to refuse.
  """
  return IdentifierLedger(
      protected_values=protected_initial_values(initial_db_state),
      guard_armed=initial_db_state is not None,
  )


def armed_ledger(initial_db_state: Any) -> IdentifierLedger:
  """The ledger for a replay that will be SCORED: no snapshot, no verdict.

  Args:
    initial_db_state: The snapshot the caller captured before the replay began.

  Returns:
    An armed :class:`IdentifierLedger`.

  Raises:
    UnscoredExecutionError: No snapshot was supplied. Without one the aligner
      is free to rewrite one pre-existing value onto another (for example
      one commit sha onto another) and publish it as PASS, so a scoring
      caller that cannot arm the guard must report an unscored ERROR instead
      of a verdict.
  """
  if initial_db_state is None:
    raise _fail(
        "gold_replay_guard_disarmed",
        "gold replay was asked to score a gold trajectory without the task's"
        " initial database state, so a recorded value that was never stale"
        " could be rebound onto an unrelated object undetected",
    )
  return ledger_for_initial_state(initial_db_state)


def replay_gold_batch(
    batch: Sequence[GoldCall],
    modules: Sequence[str],
    ledger: Optional[IdentifierLedger] = None,
) -> List[GoldCallResult]:
  """Execute one batch of gold calls, in order, against the live environment.

  Calls go through ``execute_func`` so that schema coercion and the confined
  filesystem brokering apply exactly as they do for a real agent turn. Before
  each call its recorded arguments are rebound onto the identifiers this run
  minted, and after it the live result is aligned with the recorded observation
  so later calls inherit the same substitutions.

  A call whose live outcome contradicts its recorded observation is recorded as
  a divergence on the result rather than raised here, so the caller can report
  every degraded call at once; :func:`assert_replay_faithful` converts that into
  the typed unscored error a caller must not score through.

  Args:
    batch: One model turn's calls.
    modules: The task's connector modules.
    ledger: Identifier substitutions and refusals shared across the whole
      gold trajectory; created fresh (batch-local, and with an EMPTY protected
      set) when omitted, so callers that score a replay must pass one built
      from the task's initial database state.

  Returns:
    One :class:`GoldCallResult` per call, in order, each carrying the
    substitutions written into it and the bindings its observation was refused.

  Raises:
    UnscoredExecutionError: A gold call is not executable in this environment
      (see :func:`_verify_call_executable`), or the execution boundary failed.
    EvaluationDispositionError: Propagated unchanged from ``execute_func``.
  """
  if ledger is None:
    ledger = IdentifierLedger()
  results = []
  for call in batch:
    module_name, function_name = _verify_call_executable(call, modules)
    applied: List[IdentifierSubstitution] = []
    from multiverse.gold_replay.identifiers import learn_call
    from multiverse.gold_replay.identifiers import notes_delete_matches
    from multiverse.gold_replay.identifiers import rebind_call

    arguments = rebind_call(call, ledger, applied)
    print(f"\nGold call {call.tool_call_id}: {call.name}")
    if applied:
      print(f"Arguments (identifiers rebound): {arguments}")
      print(f"Recorded arguments: {call.arguments}")
      for substitution in applied:
        print(
            f"  rebound {substitution.path}:"
            f" {substitution.recorded!r} -> {substitution.live!r}"
        )
      print()
    else:
      print(f"Arguments: {arguments}\n")
    result = execute_func(module_name, function_name, arguments)
    divergence = classify_call_divergence(call, result, rebound=bool(applied))
    if divergence is None and not notes_delete_matches(call, result, ledger):
      divergence = GoldCallDivergence(
          kind="gold_list_delete_result_diverged",
          detail=(
              f"{call.tool_call_id}: deletion result differs after"
              " parent-scoped item-ID normalization"
          ),
      )
    if divergence is not None:
      print(f"### Gold replay divergence: {divergence.detail} ###")
    already_refused = len(ledger.refusals)
    if divergence is None:
      try:
        learn_call(call, result, ledger)
      except Exception as error:
        error.replay_live_result = result
        error.replay_live_arguments = arguments
        raise
    refused = tuple(ledger.refusals[already_refused:])
    for refusal in refused:
      print(f"### Gold replay refused a binding: {refusal.detail} ###")
    results.append(
        GoldCallResult(
            call=call,
            module=module_name,
            function=function_name,
            arguments=arguments,
            result=result,
            divergence=divergence,
            substitutions=tuple(applied),
            refused_bindings=refused,
            guard_armed=ledger.guard_armed,
            protected_value_count=len(ledger.protected_values),
        )
    )
  return results


def replay_gold_batches(
    batches: Sequence[Sequence[GoldCall]],
    modules: Sequence[str],
    initial_db_state: Any = None,
) -> List[List[GoldCallResult]]:
  """Execute every batch in gold trajectory order via :func:`replay_gold_batch`.

  The environment is verified for the whole gold trajectory first, so an
  unexecutable gold call is reported before anything has mutated the task's
  databases. One ledger is shared across batches: an id minted by batch 3 is
  available to batch 11.

  Args:
    batches: The gold trajectory's per-turn call batches.
    modules: The task's connector modules.
    initial_db_state: The snapshot taken before the replay began, used to
      protect values that were never stale. Omitting it disables that
      protection, which every result then reports through ``guard_armed``; a
      caller that scores the replay must supply it (see :func:`armed_ledger`).
  """
  verify_gold_execution_environment(batches, modules)
  ledger = ledger_for_initial_state(initial_db_state)
  return [replay_gold_batch(batch, modules, ledger) for batch in batches]


# ---------------------------------------------------------------------------
# Publishable audit records
# ---------------------------------------------------------------------------
def substitution_records(
    replayed: Sequence[Sequence[GoldCallResult]],
) -> List[Dict[str, Any]]:
  """Every applied substitution, flattened for a per-task result record.

  Counting rebound calls says a rewrite happened; only this says *what* was
  rewritten, which is the difference between an auditable replay and one whose
  substitutions can be reconstructed solely by grepping a task log.
  """
  return [
      {
          "call": result.call.tool_call_id,
          "name": result.call.name,
          "path": substitution.path,
          "recorded": substitution.recorded,
          "live": substitution.live,
          "context": substitution.context,
      }
      for batch in replayed
      for result in batch
      for substitution in result.substitutions
  ]


def replay_guard_record(
    replayed: Sequence[Sequence[GoldCallResult]],
) -> Dict[str, Any]:
  """Whether the never-stale invariant was actually enforced, for the record.

  An empty ``refused_bindings`` list means two opposite things depending on
  this: "the guard was armed and found nothing to refuse" or "there was no
  guard". A published record that cannot separate them cannot certify anything,
  so the flag and the size of the snapshot behind it travel with every result.
  """
  for batch in replayed:
    for result in batch:
      return {
          "armed": result.guard_armed,
          "protected_values": result.protected_value_count,
      }
  return {"armed": False, "protected_values": 0}


def refused_binding_records(
    replayed: Sequence[Sequence[GoldCallResult]],
) -> List[Dict[str, Any]]:
  """Every refused binding, flattened for a per-task result record."""
  return [
      {
          "call": result.call.tool_call_id,
          "name": result.call.name,
          "path": refusal.path,
          "recorded": refusal.recorded,
          "live": refusal.live,
          "reason": refusal.reason,
          "detail": refusal.detail,
      }
      for batch in replayed
      for result in batch
      for refusal in result.refused_bindings
  ]
