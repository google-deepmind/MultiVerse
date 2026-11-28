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

"""Empty-final-response termination + structured terminal recording.

Official clients preserve source-owned terminal enums. The common model-call
boundary validates them before output can be scored; empty output with no
structured reason is conservatively unscored at save time. Model-authored
error prose is never a classification channel.

Covers:
- is_empty_final_response: empty / whitespace / None / OpenHands sentinel ->
  True; real text -> False
- AnthropicClient records stop_reason and a canonical terminal record
- GeminiClient records finish_reason and a canonical terminal record
- rewrap_ai_message carries the audit attributes (usage_metadata,
  stop/finish reason) through the MT loop's history re-wrap, so they reach
  MT result files
"""

import unittest
from unittest import mock

from multiverse.execution.engine import is_empty_final_response
from multiverse.execution.response_normalization import response_text_for_user_simulator
from multiverse.harnesses.openhands.backend import OPENHANDS_NO_OUTPUT_SENTINEL
from multiverse.providers.anthropic_client import AnthropicClient
from multiverse.providers.gemini_client import GeminiClient


class IsEmptyFinalResponseTest(unittest.TestCase):

  def test_empty_forms(self):
    for v in [None, "", "   ", "\n\t", OPENHANDS_NO_OUTPUT_SENTINEL]:
      self.assertTrue(is_empty_final_response(v), repr(v))

  def test_real_answers_are_not_empty(self):
    for v in ["Done — the reminder is set.", "0", " ok "]:
      self.assertFalse(is_empty_final_response(v), repr(v))

  def test_openhands_marker_is_not_exposed_to_user_simulator(self):
    self.assertEqual(
        response_text_for_user_simulator(OPENHANDS_NO_OUTPUT_SENTINEL), ""
    )
    self.assertEqual(
        response_text_for_user_simulator("Real model response"),
        "Real model response",
    )


class AnthropicRecordingTest(unittest.TestCase):

  def _client(self):
    with mock.patch("multiverse.providers.anthropic_client.Anthropic"):
      return AnthropicClient(api_keys=["k"], model_name="claude-fable-5")

  def _resp(self, stop_reason, blocks=()):
    resp = mock.Mock()
    resp.stop_reason = stop_reason
    resp.content = list(blocks)
    resp.usage = mock.Mock(input_tokens=10, output_tokens=5)
    return resp

  def test_stop_reason_recorded(self):
    block = mock.Mock()
    block.type = "text"
    block.text = "hello"
    msg = self._client()._parse_anthropic_response(
        self._resp("end_turn", [block])
    )
    self.assertEqual(msg.stop_reason, "end_turn")
    self.assertEqual(msg.terminal_outcome["status"], "end_turn")

  def test_refusal_is_recorded_structurally_and_parses_empty(self):
    msg = self._client()._parse_anthropic_response(self._resp("refusal"))
    self.assertEqual(msg.stop_reason, "refusal")
    self.assertEqual(msg.content, [])
    self.assertEqual(msg.tool_calls, [])
    self.assertEqual(msg.terminal_outcome["status"], "refusal")


class GeminiRecordingTest(unittest.TestCase):

  def _client(self):
    return GeminiClient(api_keys=["k"], model_name="gemini-3.1-pro-preview")

  def _resp(self, finish_name, parts=()):
    fr = mock.Mock()
    fr.name = finish_name
    candidate = mock.Mock()
    candidate.finish_reason = fr
    candidate.content = mock.Mock(parts=list(parts))
    resp = mock.Mock(spec=["candidates", "usage_metadata"])
    resp.candidates = [candidate]
    resp.usage_metadata = None
    return resp

  def test_finish_reason_recorded(self):
    msg = self._client()._parse_gemini_response(self._resp("STOP"))
    self.assertEqual(msg.finish_reason, "STOP")
    self.assertEqual(msg.terminal_outcome["status"], "stop")

  def test_blocked_finishes_are_recorded_without_parsing_prose(self):
    for fr in ["SAFETY", "RECITATION", "MALFORMED_FUNCTION_CALL"]:
      msg = self._client()._parse_gemini_response(self._resp(fr))
      self.assertEqual(msg.finish_reason, fr)
      self.assertEqual(msg.tool_calls, [])
      self.assertEqual(msg.terminal_outcome["status"], fr.lower())


class RewrapAiMessageTest(unittest.TestCase):

  def test_rewrap_carries_audit_attributes(self):
    from multiverse.execution.multi_turn import rewrap_ai_message
    from multiverse.providers.messages import AIMessage

    original = AIMessage(
        content=[{"type": "text", "text": "hi"}],
        tool_calls=[{"id": "c1", "name": "t", "args": {}}],
        usage_metadata={
            "input_tokens": 1,
            "output_tokens": 2,
            "total_tokens": 3,
        },
        stop_reason="refusal",
        response_diagnostics={
            "execution_status": "finished",
            "finish": "stop",
        },
        terminal_outcome={"source": "anthropic", "status": "refusal"},
        trace_projection_version=2,
        native_turn_id="turn-1",
        native_turn_index=3,
        projection_role="native_turn_start",
        semantic_batch_count=0,
        arbitrary_extra="must not cross the trusted rewrap boundary",
    )
    rewrapped = rewrap_ai_message(original)
    self.assertEqual(rewrapped.content, original.content)
    self.assertEqual(rewrapped.tool_calls, original.tool_calls)
    # The audit attrs must survive the MT-loop re-wrap AND serialization, so
    # that MT result files carry usage_metadata and the recorded stop/finish
    # reason.
    data = rewrapped.to_dict()["data"]
    self.assertEqual(data["stop_reason"], "refusal")
    self.assertEqual(data["usage_metadata"]["total_tokens"], 3)
    self.assertEqual(
        data["response_diagnostics"],
        {"execution_status": "finished", "finish": "stop"},
    )
    self.assertEqual(
        data["terminal_outcome"],
        {"source": "anthropic", "status": "refusal"},
    )
    self.assertEqual(
        {
            key: data[key]
            for key in (
                "trace_projection_version",
                "native_turn_id",
                "native_turn_index",
                "projection_role",
                "semantic_batch_count",
            )
        },
        {
            "trace_projection_version": 2,
            "native_turn_id": "turn-1",
            "native_turn_index": 3,
            "projection_role": "native_turn_start",
            "semantic_batch_count": 0,
        },
    )
    self.assertNotIn("arbitrary_extra", data)

  def test_rewrap_omits_absent_attributes(self):
    from multiverse.execution.multi_turn import rewrap_ai_message
    from multiverse.providers.messages import AIMessage

    rewrapped = rewrap_ai_message(AIMessage(content="x", tool_calls=[]))
    self.assertNotIn("stop_reason", rewrapped.to_dict()["data"])


if __name__ == "__main__":
  unittest.main()
