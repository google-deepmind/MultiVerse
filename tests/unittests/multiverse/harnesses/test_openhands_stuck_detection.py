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

"""Contracts for the pinned OpenHands action/error recovery behavior."""

from dataclasses import dataclass

import pytest

openhands_sdk = pytest.importorskip("openhands.sdk")

from openhands.sdk.conversation.stuck_detector import StuckDetector  # noqa: E402
from openhands.sdk.event import ActionEvent  # noqa: E402
from openhands.sdk.event import AgentErrorEvent  # noqa: E402
from openhands.sdk.llm import MessageToolCall  # noqa: E402
from openhands.sdk.llm import TextContent  # noqa: E402


@dataclass
class _State:
  events: list[object]

  def active_branch(self, limit=None):
    if limit is None:
      return list(self.events)
    return list(self.events[-limit:])


def _append_failed_call(events: list[object], index: int) -> None:
  call_id = f"call-{index}"
  events.append(
      ActionEvent(
          thought=[TextContent(text="Retry the same tool call")],
          action=None,
          tool_name="multiverse",
          tool_call_id=call_id,
          tool_call=MessageToolCall(
              id=call_id,
              name="multiverse",
              arguments='{"query":"same"}',
              origin="completion",
          ),
          llm_response_id=f"response-{index}",
      )
  )
  events.append(
      AgentErrorEvent(
          tool_name="multiverse",
          tool_call_id=call_id,
          error="The same arguments are invalid",
      )
  )


def test_repeating_action_error_gets_one_nudge_before_hard_stop():
  events: list[object] = []
  detector = StuckDetector(_State(events))

  for index in range(3):
    _append_failed_call(events, index)

  nudge = detector.get_action_error_nudge()
  assert nudge is not None
  assert "same arguments 3 times" in nudge
  assert detector.get_action_error_nudge() is None
  assert detector.is_stuck() is False

  _append_failed_call(events, 3)

  assert detector.get_action_error_nudge() is None
  assert detector.is_stuck() is True
