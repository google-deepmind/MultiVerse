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

"""Tests for multiverse.providers.gemini_client."""

import base64
from types import SimpleNamespace
import unittest
from unittest import mock

from multiverse.exceptions import ScoreableModelError
from multiverse.exceptions import UnscoredExecutionError
from multiverse.providers.gemini_client import GeminiClient
from multiverse.providers.terminal_outcome import enforce_message_terminal_outcome


def _make_part(
    text=None, thought=False, thought_signature=None, function_call=None
):
  """Build a mock Gemini Part object."""
  return SimpleNamespace(
      text=text,
      thought=thought,
      thought_signature=thought_signature,
      function_call=function_call,
  )


def _make_part_no_signature_attr(text=None, thought=False, function_call=None):
  """Build a mock Part that doesn't have thought_signature at all."""
  return SimpleNamespace(
      text=text, thought=thought, function_call=function_call
  )


def _make_response(parts, text=None):
  """Build a mock Gemini response with candidates → content → parts."""
  content = SimpleNamespace(parts=parts)
  candidate = SimpleNamespace(content=content, finish_reason="STOP")
  resp = SimpleNamespace(candidates=[candidate])
  if text is not None:
    resp.text = text
  return resp


def _make_empty_response(text=None):
  """Build a mock response with no candidates."""
  resp = SimpleNamespace(candidates=[])
  if text is not None:
    resp.text = text
  return resp


class TestParseGeminiResponse(unittest.TestCase):
  """Tests for GeminiClient._parse_gemini_response()."""

  def setUp(self):
    # Create a minimal GeminiClient without connecting to the API.
    # We only need the instance to call _parse_gemini_response.
    self.client = object.__new__(GeminiClient)
    self.client._call_counter = 0

  # --- core behavior ---

  def test_text_only_response(self):
    """Single text part produces a structured dict, not a raw string."""
    response = _make_response(
        parts=[_make_part(text="Hello world")],
        text="Hello world",
    )
    result = self.client._parse_gemini_response(response)

    self.assertEqual(len(result.content), 1)
    self.assertIsInstance(result.content[0], dict)
    self.assertEqual(result.content[0]["type"], "text")
    self.assertEqual(result.content[0]["text"], "Hello world")
    self.assertIsNone(result.content[0]["signature"])
    self.assertEqual(result.tool_calls, [])

  def test_thinking_and_text_response(self):
    """Thinking + text parts both appear as structured dicts."""
    response = _make_response(
        parts=[
            _make_part(text="Let me think...", thought=True),
            _make_part(text="The answer is 42"),
        ],
    )
    result = self.client._parse_gemini_response(response)

    self.assertEqual(len(result.content), 2)
    self.assertEqual(result.content[0]["type"], "thinking")
    self.assertEqual(result.content[0]["thinking"], "Let me think...")
    self.assertEqual(result.content[1]["type"], "text")
    self.assertEqual(result.content[1]["text"], "The answer is 42")

  def test_no_raw_string_in_content(self):
    """Content must never contain raw strings — only structured dicts."""
    response = _make_response(
        parts=[_make_part(text="Hello")],
        text="Hello",  # response.text is set but must NOT be appended
    )
    result = self.client._parse_gemini_response(response)

    for item in result.content:
      self.assertIsInstance(
          item,
          dict,
          f"Expected dict in content, got {type(item).__name__}: {item!r}",
      )

  def test_function_call_extraction(self):
    """Function call parts produce tool_calls with id, name, args, signature."""
    fc = SimpleNamespace(
        name="gridwell_mail_send", args={"to": "a@b.com", "body": "Hi"}
    )
    response = _make_response(
        parts=[_make_part(text=None, function_call=fc)],
    )
    result = self.client._parse_gemini_response(response)

    self.assertEqual(len(result.tool_calls), 1)
    tc = result.tool_calls[0]
    self.assertEqual(tc["name"], "gridwell_mail_send")
    self.assertEqual(tc["args"], {"to": "a@b.com", "body": "Hi"})
    self.assertIn("call_gridwell_mail_send_", tc["id"])

  def test_function_call_preserves_provider_issued_id(self):
    """Gemini 3 returns a unique id with every functionCall, and the
    matching functionResponse must preserve it exactly -- so the canonical
    tool_call id must be the provider's own id, not a synthesized one."""
    fc = SimpleNamespace(
        id="call_provider_123",
        name="gridwell_mail_send",
        args={"to": "a@b.com"},
    )
    response = _make_response(parts=[_make_part(text=None, function_call=fc)])

    result = self.client._parse_gemini_response(response)

    self.assertEqual(len(result.tool_calls), 1)
    self.assertEqual(result.tool_calls[0]["id"], "call_provider_123")

  def test_function_call_without_provider_id_falls_back_to_synthetic(self):
    """A response with no provider id gets the synthetic hash-and-counter
    id."""
    fc = SimpleNamespace(name="gridwell_mail_send", args={"to": "a@b.com"})
    response = _make_response(parts=[_make_part(text=None, function_call=fc)])

    result = self.client._parse_gemini_response(response)

    self.assertIn("call_gridwell_mail_send_", result.tool_calls[0]["id"])

  def test_function_call_blank_provider_id_falls_back_to_synthetic(self):
    """An empty-string id is not a valid identity -- treat it the same as
    absent rather than replaying a blank id."""
    fc = SimpleNamespace(
        id="", name="gridwell_mail_send", args={"to": "a@b.com"}
    )
    response = _make_response(parts=[_make_part(text=None, function_call=fc)])

    result = self.client._parse_gemini_response(response)

    self.assertIn("call_gridwell_mail_send_", result.tool_calls[0]["id"])

  def test_thinking_with_signature(self):
    """Thought signature bytes are base64-encoded in output."""
    sig_bytes = b"\x01\x02\x03\x04"
    response = _make_response(
        parts=[
            _make_part(
                text="thinking...", thought=True, thought_signature=sig_bytes
            )
        ],
    )
    result = self.client._parse_gemini_response(response)

    expected_sig = base64.b64encode(sig_bytes).decode("utf-8")
    self.assertEqual(result.content[0]["signature"], expected_sig)

  def test_signature_hasattr_guard(self):
    """Parts without thought_signature attribute don't raise."""
    response = _make_response(
        parts=[_make_part_no_signature_attr(text="Hello")],
    )
    result = self.client._parse_gemini_response(response)

    self.assertEqual(len(result.content), 1)
    self.assertIsNone(result.content[0]["signature"])

  # --- fallback ---

  def test_fallback_when_no_parts(self):
    """When no candidates have parts, fall back to response.text as structured dict."""
    resp = _make_empty_response(text="Fallback text")
    result = self.client._parse_gemini_response(resp)

    self.assertEqual(len(result.content), 1)
    self.assertIsInstance(result.content[0], dict)
    self.assertEqual(result.content[0]["type"], "text")
    self.assertEqual(result.content[0]["text"], "Fallback text")

  def test_empty_response(self):
    """No candidates and no text → empty content and tool_calls."""
    resp = _make_empty_response()
    result = self.client._parse_gemini_response(resp)

    self.assertEqual(result.content, [])
    self.assertEqual(result.tool_calls, [])

  def test_multiple_candidates_fail_closed_before_combined_body_is_scored(self):
    """A blocked secondary candidate cannot hide behind candidate zero STOP."""
    safe = SimpleNamespace(
        content=SimpleNamespace(parts=[_make_part(text="safe")]),
        finish_reason="STOP",
    )
    blocked = SimpleNamespace(
        content=SimpleNamespace(parts=[_make_part(text="blocked partial")]),
        finish_reason="SAFETY",
    )
    response = SimpleNamespace(candidates=[safe, blocked])

    result = self.client._parse_gemini_response(response)

    with self.assertRaises(UnscoredExecutionError) as raised:
      enforce_message_terminal_outcome(result)
    self.assertEqual(raised.exception.error_kind, "terminal_metadata_conflict")

  def test_malformed_finish_is_scored_unless_valid_tool_calls_remain(self):
    call = SimpleNamespace(name="lookup", args={"q": "x"}, id=None)
    for parts, scored in (
        ([_make_part(text="partial")], True),
        ([_make_part(function_call=call)], False),
    ):
      response = _make_response(parts)
      response.candidates[0].finish_reason = "MALFORMED_FUNCTION_CALL"

      result = self.client._parse_gemini_response(response)

      self.assertEqual(result.finish_reason, "MALFORMED_FUNCTION_CALL")
      if scored:
        with self.assertRaises(ScoreableModelError) as raised:
          enforce_message_terminal_outcome(result)
        self.assertEqual(raised.exception.error_kind, "malformed")
      else:
        enforce_message_terminal_outcome(result)
        self.assertEqual(result.tool_calls[0]["name"], "lookup")

  def test_any_concrete_prompt_block_reason_is_a_policy_block(self):
    response = _make_empty_response()
    response.prompt_feedback = SimpleNamespace(block_reason="MODEL_ARMOR")

    result = self.client._parse_gemini_response(response)

    with self.assertRaises(ScoreableModelError) as raised:
      enforce_message_terminal_outcome(result)
    self.assertEqual(raised.exception.error_kind, "policy_block")

  # --- complex ---

  def test_mixed_thinking_text_and_tool_call(self):
    """Complex response with thinking, text, and function call parts."""
    sig_bytes = b"\xAB\xCD"
    fc = SimpleNamespace(name="search", args={"q": "test"})
    response = _make_response(
        parts=[
            _make_part(
                text="Reasoning about the query...",
                thought=True,
                thought_signature=sig_bytes,
            ),
            _make_part(text="I'll search for that.", thought_signature=None),
            _make_part(function_call=fc, thought_signature=sig_bytes),
        ],
        text="I'll search for that.",
    )
    result = self.client._parse_gemini_response(response)

    # Content keeps the tool call at its native position for verifier traces.
    self.assertEqual(len(result.content), 3)
    self.assertEqual(result.content[0]["type"], "thinking")
    self.assertEqual(result.content[1]["type"], "text")
    self.assertEqual(result.content[2]["type"], "tool_use")
    self.assertEqual(result.content[2]["id"], result.tool_calls[0]["id"])
    self.assertEqual(result.content[2]["input"], {"q": "test"})
    self.assertNotIn("signature", result.content[2])
    # No raw strings
    for item in result.content:
      self.assertIsInstance(item, dict)

    # Tool calls
    self.assertEqual(len(result.tool_calls), 1)
    self.assertEqual(result.tool_calls[0]["name"], "search")
    # Tool call has signature
    expected_sig = base64.b64encode(sig_bytes).decode("utf-8")
    self.assertEqual(result.tool_calls[0]["signature"], expected_sig)


if __name__ == "__main__":
  unittest.main()
