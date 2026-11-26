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

"""Tests for multiverse.utils.misc_utils."""

from types import SimpleNamespace
import unittest

from multiverse.utils.misc_utils import get_text_from_response


class TestGetTextFromResponse(unittest.TestCase):
  """Tests for get_text_from_response()."""

  def test_extracts_text_from_structured_content(self):
    """Structured text dicts are extracted correctly."""
    response = SimpleNamespace(
        content=[
            {"type": "text", "text": "Hello world"},
        ]
    )
    self.assertEqual(get_text_from_response(response), "Hello world")

  def test_skips_thinking_blocks(self):
    """Thinking blocks are skipped, only text is extracted."""
    response = SimpleNamespace(
        content=[
            {"type": "thinking", "thinking": "Let me reason about this..."},
            {"type": "text", "text": "The answer is 42"},
        ]
    )
    self.assertEqual(get_text_from_response(response), "The answer is 42")

  def test_handles_raw_strings(self):
    """Raw strings in a content list are extracted."""
    response = SimpleNamespace(content=["raw text"])
    self.assertEqual(get_text_from_response(response), "raw text")

  def test_handles_string_content(self):
    """Plain string content (not a list) is returned as-is."""
    response = SimpleNamespace(content="plain string")
    self.assertEqual(get_text_from_response(response), "plain string")

  def test_handles_empty_content(self):
    """Response without content attribute returns empty string."""
    response = SimpleNamespace()
    self.assertEqual(get_text_from_response(response), "")

  def test_handles_none_content(self):
    """Provider-null content is absence of text, not the string 'None'."""
    response = SimpleNamespace(content=None)
    self.assertEqual(get_text_from_response(response), "")

  def test_concatenates_multiple_text_parts(self):
    """Multiple text parts are concatenated."""
    response = SimpleNamespace(
        content=[
            {"type": "text", "text": "Hello "},
            {"type": "text", "text": "world"},
        ]
    )
    self.assertEqual(get_text_from_response(response), "Hello world")

  def test_skips_thinking_extracts_multiple_text(self):
    """Mixed thinking and text: only text parts concatenated."""
    response = SimpleNamespace(
        content=[
            {"type": "thinking", "thinking": "step 1"},
            {"type": "text", "text": "First. "},
            {"type": "thinking", "thinking": "step 2"},
            {"type": "text", "text": "Second."},
        ]
    )
    self.assertEqual(get_text_from_response(response), "First. Second.")

  def test_empty_list_content(self):
    """Empty content list returns empty string."""
    response = SimpleNamespace(content=[])
    self.assertEqual(get_text_from_response(response), "")


if __name__ == "__main__":
  unittest.main()
