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

"""Keep OpenHands executor failures structural instead of model-visible.

OpenHands SDK 1.40.1's ``ParallelToolExecutor._run_safe`` converts every
exception raised while resolving resources, acquiring locks, running a tool,
or constructing its events into an ``AgentErrorEvent``.  That is useful for an
interactive agent, but it destroys the distinction between a malformed model
action and a broken harness/tool runtime.

The patch below is deliberately source-bound and stateless.  It replaces that
exact pinned method with the same control flow, while allowing only
MultiVerse's typed scoreable/unscored outcomes to escape unchanged and converting
every other swallowed exception to ``unresolved``.  The pinned
``LocalConversation.run`` wrapper is patched as well so its explicit
``__cause__`` does not hide those exact typed objects.  There is no active-turn
global, latch, or stale evidence that another conversation could consume.
"""

from __future__ import annotations

from functools import wraps
import importlib

from multiverse.exceptions import EvaluationDispositionError
from multiverse.exceptions import ScoreableModelError
from multiverse.exceptions import UnscoredExecutionError

_TYPED_MULTIVERSE_ERRORS = (
    EvaluationDispositionError,
    UnscoredExecutionError,
    ScoreableModelError,
)


def _typed_explicit_cause(error: BaseException) -> BaseException | None:
  """Return a bounded MultiVerse cause, never an implicit ``__context__``."""
  current: BaseException | None = error
  seen: set[int] = set()
  for _ in range(8):
    if current is None or id(current) in seen:
      return None
    seen.add(id(current))
    if isinstance(current, _TYPED_MULTIVERSE_ERRORS):
      return current
    current = current.__cause__
  return None


def _install_parallel_executor_patch(executor_class, logger) -> None:
  original = executor_class._run_safe
  if getattr(original, "_multiverse_executor_failure_capture", False):
    return

  @wraps(original)
  def source_bound_run_safe(
      self,
      action,
      tool_runner,
      tool=None,
      cancel_token=None,
  ):
    def run_tool():
      try:
        return tool_runner(action)
      except _TYPED_MULTIVERSE_ERRORS:
        raise

    try:
      if cancel_token is not None and cancel_token.is_cancelled:
        logger.info(
            "Skipping tool '%s' - cancelled before execution",
            action.tool_name,
        )
        return self._cancelled_error(action)

      if tool is None:
        return run_tool()

      # These are the same pinned 1.40.1 source calls.  Keeping them inside
      # this try is important: the upstream implementation flattens failures
      # from declared_resources(), lock-key resolution, lock acquisition, the
      # runner, and runner-side event construction at this one boundary.
      resources = self._extract_declared_resources(action, tool)
      lock_keys = self._resolve_lock_keys(resources, tool)
      if not lock_keys:
        return run_tool()
      with self._lock_manager.lock(*lock_keys):
        return run_tool()
    except _TYPED_MULTIVERSE_ERRORS:
      raise
    except Exception as error:
      raise UnscoredExecutionError(
          error_kind="openhands_tool_executor_failure",
          phase="openhands_tool_execution",
          detail=(
              "OpenHands encountered an unexpected exception inside its tool"
              " executor boundary"
          ),
      ) from error

  source_bound_run_safe._multiverse_executor_failure_capture = True
  executor_class._run_safe = source_bound_run_safe


def _install_local_conversation_patch(
    conversation_class, conversation_run_error_type
) -> None:
  original = conversation_class.run
  if getattr(original, "_multiverse_typed_cause_recovery", False):
    return

  @wraps(original)
  def source_bound_run(self, *args, **kwargs):
    try:
      return original(self, *args, **kwargs)
    except Exception as error:
      # Match the exact imported class identity.  Exception names, modules,
      # messages, and implicit/suppressed __context__ are not evidence.
      if type(error) is conversation_run_error_type:
        typed = _typed_explicit_cause(error.__cause__)
        if typed is not None:
          raise typed
      raise

  source_bound_run._multiverse_typed_cause_recovery = True
  conversation_class.run = source_bound_run


def install_openhands_executor_failure_capture() -> None:
  """Patch the exact pinned executor and local conversation boundaries."""
  parallel_module = importlib.import_module(
      "openhands.sdk.agent.parallel_executor"
  )
  conversation_module = importlib.import_module(
      "openhands.sdk.conversation.impl.local_conversation"
  )
  conversation_exceptions = importlib.import_module(
      "openhands.sdk.conversation.exceptions"
  )
  _install_parallel_executor_patch(
      parallel_module.ParallelToolExecutor,
      parallel_module.logger,
  )
  _install_local_conversation_patch(
      conversation_module.LocalConversation,
      conversation_exceptions.ConversationRunError,
  )


__all__ = ["install_openhands_executor_failure_capture"]
