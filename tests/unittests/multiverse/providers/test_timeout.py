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

"""Tests for multiverse.providers.timeout."""

import os
import unittest
from unittest.mock import patch

from multiverse.providers.timeout import _DEFAULT_TIMEOUT_SECONDS
from multiverse.providers.timeout import _MAX_TIMEOUT_SECONDS
from multiverse.providers.timeout import _MIN_TIMEOUT_SECONDS
from multiverse.providers.timeout import get_client_timeout
from multiverse.providers.timeout import LLM_REQUEST_TIMEOUT_ANTHROPIC
from multiverse.providers.timeout import LLM_REQUEST_TIMEOUT_GEMINI
from multiverse.providers.timeout import LLM_REQUEST_TIMEOUT_OPENAI
from multiverse.providers.timeout import LLM_REQUEST_TIMEOUT_OPENROUTER


class TestGetClientTimeout(unittest.TestCase):

  def test_returns_default_when_env_var_not_set(self):
    """Returns LLM_CALL_TIMEOUT_SECONDS when the env var is absent."""
    from multiverse.config import LLM_CALL_TIMEOUT_SECONDS

    with patch.dict(os.environ, {}, clear=True):
      result = get_client_timeout(LLM_REQUEST_TIMEOUT_OPENAI)
      self.assertEqual(result, _DEFAULT_TIMEOUT_SECONDS)
      self.assertEqual(result, LLM_CALL_TIMEOUT_SECONDS)

  def test_returns_float_from_env_var(self):
    """Parses integer string from env var into float."""
    with patch.dict(os.environ, {LLM_REQUEST_TIMEOUT_OPENAI: "1800"}):
      result = get_client_timeout(LLM_REQUEST_TIMEOUT_OPENAI)
      self.assertEqual(result, 1800.0)
      self.assertIsInstance(result, float)

  def test_returns_float_for_fractional_values(self):
    """Parses fractional string from env var into float."""
    with patch.dict(os.environ, {LLM_REQUEST_TIMEOUT_ANTHROPIC: "300.5"}):
      result = get_client_timeout(LLM_REQUEST_TIMEOUT_ANTHROPIC)
      self.assertEqual(result, 300.5)

  def test_each_provider_env_var_is_independent(self):
    """Different provider env vars return different values."""
    env = {
        LLM_REQUEST_TIMEOUT_ANTHROPIC: "600",
        LLM_REQUEST_TIMEOUT_OPENAI: "1800",
        LLM_REQUEST_TIMEOUT_GEMINI: "900",
    }
    with patch.dict(os.environ, env, clear=True):
      self.assertEqual(get_client_timeout(LLM_REQUEST_TIMEOUT_ANTHROPIC), 600.0)
      self.assertEqual(get_client_timeout(LLM_REQUEST_TIMEOUT_OPENAI), 1800.0)
      self.assertEqual(get_client_timeout(LLM_REQUEST_TIMEOUT_GEMINI), 900.0)
      # Unset var falls back to default
      self.assertEqual(
          get_client_timeout(LLM_REQUEST_TIMEOUT_OPENROUTER),
          float(_DEFAULT_TIMEOUT_SECONDS),
      )

  def test_returns_default_for_non_numeric_string(self):
    """Falls back to default when env var is not a valid number."""
    with patch.dict(os.environ, {LLM_REQUEST_TIMEOUT_OPENAI: "not_a_number"}):
      self.assertEqual(
          get_client_timeout(LLM_REQUEST_TIMEOUT_OPENAI),
          _DEFAULT_TIMEOUT_SECONDS,
      )

  def test_returns_default_for_empty_string(self):
    """Falls back to default when env var is empty."""
    with patch.dict(os.environ, {LLM_REQUEST_TIMEOUT_OPENAI: ""}):
      self.assertEqual(
          get_client_timeout(LLM_REQUEST_TIMEOUT_OPENAI),
          _DEFAULT_TIMEOUT_SECONDS,
      )

  def test_returns_default_for_negative_value(self):
    """Falls back to default when env var is negative."""
    with patch.dict(os.environ, {LLM_REQUEST_TIMEOUT_OPENAI: "-10"}):
      self.assertEqual(
          get_client_timeout(LLM_REQUEST_TIMEOUT_OPENAI),
          _DEFAULT_TIMEOUT_SECONDS,
      )

  def test_returns_default_for_zero(self):
    """Falls back to default when env var is zero."""
    with patch.dict(os.environ, {LLM_REQUEST_TIMEOUT_OPENAI: "0"}):
      self.assertEqual(
          get_client_timeout(LLM_REQUEST_TIMEOUT_OPENAI),
          _DEFAULT_TIMEOUT_SECONDS,
      )

  def test_returns_default_when_above_max(self):
    """Falls back to default when env var exceeds max."""
    with patch.dict(os.environ, {LLM_REQUEST_TIMEOUT_OPENAI: "7200"}):
      self.assertEqual(
          get_client_timeout(LLM_REQUEST_TIMEOUT_OPENAI),
          _DEFAULT_TIMEOUT_SECONDS,
      )

  def test_accepts_min_boundary(self):
    """Accepts the minimum allowed timeout."""
    with patch.dict(
        os.environ, {LLM_REQUEST_TIMEOUT_OPENAI: str(_MIN_TIMEOUT_SECONDS)}
    ):
      self.assertEqual(
          get_client_timeout(LLM_REQUEST_TIMEOUT_OPENAI), _MIN_TIMEOUT_SECONDS
      )

  def test_accepts_max_boundary(self):
    """Accepts the maximum allowed timeout."""
    with patch.dict(
        os.environ, {LLM_REQUEST_TIMEOUT_OPENAI: str(_MAX_TIMEOUT_SECONDS)}
    ):
      self.assertEqual(
          get_client_timeout(LLM_REQUEST_TIMEOUT_OPENAI), _MAX_TIMEOUT_SECONDS
      )

  def test_returns_default_for_nan(self):
    """Falls back to default for NaN."""
    with patch.dict(os.environ, {LLM_REQUEST_TIMEOUT_OPENAI: "nan"}):
      self.assertEqual(
          get_client_timeout(LLM_REQUEST_TIMEOUT_OPENAI),
          _DEFAULT_TIMEOUT_SECONDS,
      )

  def test_returns_default_for_inf(self):
    """Falls back to default for inf."""
    with patch.dict(os.environ, {LLM_REQUEST_TIMEOUT_OPENAI: "inf"}):
      self.assertEqual(
          get_client_timeout(LLM_REQUEST_TIMEOUT_OPENAI),
          _DEFAULT_TIMEOUT_SECONDS,
      )


if __name__ == "__main__":
  unittest.main()
