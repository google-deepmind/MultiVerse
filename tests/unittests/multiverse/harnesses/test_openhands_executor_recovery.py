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

"""Regressions for exceptions flattened by OpenHands' tool executor."""

from __future__ import annotations

import inspect
import sys
from types import ModuleType
from types import SimpleNamespace

import pytest

from multiverse.exceptions import ScoreableModelError
from multiverse.exceptions import TransientInfrastructureError
from multiverse.exceptions import UnscoredExecutionError
from multiverse.harnesses.openhands.recovery import _install_local_conversation_patch
from multiverse.harnesses.openhands.recovery import install_openhands_executor_failure_capture


def test_pinned_executor_signature_and_unexpected_error_boundary():
  module = pytest.importorskip("openhands.sdk.agent.parallel_executor")
  original_signature = inspect.signature(module.ParallelToolExecutor._run_safe)
  install_openhands_executor_failure_capture()
  wrapped = module.ParallelToolExecutor._run_safe
  assert inspect.signature(wrapped) == original_signature
  assert getattr(wrapped, "_multiverse_executor_failure_capture", False)
  install_openhands_executor_failure_capture()
  assert module.ParallelToolExecutor._run_safe is wrapped

  failure = RuntimeError("event text is not classification authority")

  def raising_runner(_action):
    raise failure

  action = SimpleNamespace(tool_name="tool", tool_call_id="call-1")
  with pytest.raises(UnscoredExecutionError) as caught:
    wrapped(object(), action, raising_runner)
  assert caught.value.unresolved_failure_record() == {
      "error_kind": "openhands_tool_executor_failure",
      "phase": "openhands_tool_execution",
  }

  validation = ValueError("model arguments failed validation")

  def invalid_runner(_action):
    raise validation

  with pytest.raises(UnscoredExecutionError) as caught:
    wrapped(object(), action, invalid_runner)
  assert caught.value.error_kind == "openhands_tool_executor_failure"


def test_pinned_resource_resolution_value_error_is_not_model_validation():
  module = pytest.importorskip("openhands.sdk.agent.parallel_executor")
  install_openhands_executor_failure_capture()
  executor = module.ParallelToolExecutor()
  action = SimpleNamespace(
      tool_name="tool", tool_call_id="call-1", action=object()
  )

  class BrokenTool:
    name = "tool"

    @staticmethod
    def declared_resources(_action):
      raise ValueError("resource declaration is broken")

  with pytest.raises(UnscoredExecutionError) as caught:
    executor._run_safe(action, lambda _action: ["not reached"], BrokenTool())
  assert caught.value.unresolved_failure_record() == {
      "error_kind": "openhands_tool_executor_failure",
      "phase": "openhands_tool_execution",
  }


@pytest.fixture
def instrumented_executor(monkeypatch):
  class FakeParallelToolExecutor:

    def _run_safe(
        self,
        action,
        tool_runner,
        tool=None,
        cancel_token=None,
    ):
      del self, tool, cancel_token
      try:
        return tool_runner(action)
      except ValueError as error:
        return [SimpleNamespace(kind="validation", error=error)]
      except Exception as error:
        return [SimpleNamespace(kind="unexpected", error=error)]

  module = ModuleType("openhands.sdk.agent.parallel_executor")
  module.ParallelToolExecutor = FakeParallelToolExecutor
  module.AgentErrorEvent = lambda **fields: SimpleNamespace(**fields)
  module.logger = SimpleNamespace(info=lambda *_args, **_kwargs: None)
  conversation_module = ModuleType(
      "openhands.sdk.conversation.impl.local_conversation"
  )
  exceptions_module = ModuleType("openhands.sdk.conversation.exceptions")

  class FakeConversationRunError(RuntimeError):
    pass

  class FakeLocalConversation:

    def run(self):
      return None

  conversation_module.LocalConversation = FakeLocalConversation
  exceptions_module.ConversationRunError = FakeConversationRunError
  monkeypatch.setitem(
      sys.modules, "openhands.sdk.agent.parallel_executor", module
  )
  monkeypatch.setitem(
      sys.modules,
      "openhands.sdk.conversation.impl.local_conversation",
      conversation_module,
  )
  monkeypatch.setitem(
      sys.modules,
      "openhands.sdk.conversation.exceptions",
      exceptions_module,
  )
  install_openhands_executor_failure_capture()
  return FakeParallelToolExecutor


def test_unexpected_exception_escapes_before_sdk_can_return_error_event(
    instrumented_executor,
):
  failure = RuntimeError("flattened into AgentErrorEvent")

  def raising_runner(_action):
    raise failure

  with pytest.raises(UnscoredExecutionError) as caught:
    instrumented_executor()._run_safe(
        SimpleNamespace(tool_name="tool", tool_call_id="call-1"),
        raising_runner,
    )
  assert caught.value.unresolved_failure_record() == {
      "error_kind": "openhands_tool_executor_failure",
      "phase": "openhands_tool_execution",
  }


def test_post_validation_value_error_is_unresolved(instrumented_executor):
  failure = ValueError("post-validation executor bug")

  def raising_runner(_action):
    raise failure

  with pytest.raises(UnscoredExecutionError) as caught:
    instrumented_executor()._run_safe(
        SimpleNamespace(tool_name="tool", tool_call_id="call-1"),
        raising_runner,
    )
  assert caught.value.error_kind == "openhands_tool_executor_failure"


def test_explicit_scoreable_model_error_remains_scoreable(
    instrumented_executor,
):
  failure = ScoreableModelError(
      error_kind="malformed", detail="model action was malformed"
  )

  def raising_runner(_action):
    raise failure

  with pytest.raises(ScoreableModelError) as caught:
    instrumented_executor()._run_safe(
        SimpleNamespace(tool_name="tool", tool_call_id="call-1"),
        raising_runner,
    )
  assert caught.value is failure


@pytest.mark.parametrize(
    "failure",
    [
        TransientInfrastructureError(
            error_kind="connection",
            phase="tool_call",
            detail="trusted transport failure",
        ),
        UnscoredExecutionError(
            error_kind="tool_protocol",
            phase="tool_call",
            detail="trusted unresolved failure",
        ),
    ],
)
def test_typed_unscored_failure_identity_is_preserved(
    instrumented_executor, failure
):
  def raising_runner(_action):
    raise failure

  with pytest.raises(type(failure)) as caught:
    instrumented_executor()._run_safe(
        SimpleNamespace(tool_name="tool", tool_call_id="call-1"),
        raising_runner,
    )
  assert caught.value is failure


def test_executor_patch_has_no_cross_turn_failure_state(instrumented_executor):
  def raising_runner(_action):
    raise RuntimeError("first turn")

  with pytest.raises(UnscoredExecutionError):
    instrumented_executor()._run_safe(object(), raising_runner)

  assert instrumented_executor()._run_safe(
      object(), lambda _action: ["ok"]
  ) == ["ok"]


def test_executor_capture_installation_is_idempotent(instrumented_executor):
  first = instrumented_executor._run_safe
  install_openhands_executor_failure_capture()
  assert instrumented_executor._run_safe is first


def test_local_conversation_wrapper_recovers_only_exact_explicit_typed_cause():
  class ConversationRunError(RuntimeError):
    pass

  typed = TransientInfrastructureError(
      error_kind="connection",
      phase="tool_call",
      detail="trusted transport failure",
  )

  class Conversation:

    def run(self):
      raise ConversationRunError("flattened") from typed

  _install_local_conversation_patch(Conversation, ConversationRunError)
  with pytest.raises(TransientInfrastructureError) as caught:
    Conversation().run()
  assert caught.value is typed

  class DerivedConversationRunError(ConversationRunError):
    pass

  class DifferentConversation:

    def run(self):
      raise DerivedConversationRunError("different type") from typed

  _install_local_conversation_patch(DifferentConversation, ConversationRunError)
  with pytest.raises(DerivedConversationRunError):
    DifferentConversation().run()
