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

"""Tests for setup_llm_evaluator in multiverse.verification.evaluator."""

from pathlib import Path
from unittest.mock import patch

import pytest

from multiverse.credentials.environment import EnvConfig
from multiverse.model_registry.exceptions import APIKeyMissingError
from multiverse.verification.evaluator import setup_llm_evaluator


def _write_env(root: Path, contents: str) -> None:
  (root / ".env").write_text(contents, encoding="utf-8")


@pytest.fixture(autouse=True)
def _restore_env_config():
  previous = {
      name: value for name, value in vars(EnvConfig).items() if name.isupper()
  }
  try:
    yield
  finally:
    for name, value in previous.items():
      setattr(EnvConfig, name, value)


def test_non_gemini_verifier_does_not_require_gemini_key(tmp_path):
  _write_env(tmp_path, "OPENAI_API_KEY=selected-verifier-key\n")
  selected_client = object()

  with (
      patch.dict("os.environ", {}, clear=True),
      patch(
          "multiverse.credentials.views.get_active_credential_snapshot",
          return_value=None,
      ),
      patch(
          "multiverse.providers.model_factory.get_active_credential_snapshot",
          return_value=None,
      ),
      patch("multiverse.verification.evaluator.PROJECT_ROOT", tmp_path),
      patch(
          "multiverse.providers.model_factory.OpenAIClient",
          return_value=selected_client,
      ) as openai_client,
  ):
    evaluator = setup_llm_evaluator({}, evaluator_model="gpt_5_4")

  assert evaluator.llm is selected_client
  openai_client.assert_called_once_with(
      model_name="gpt-5.4",
      # GPT-5.4 declares no sampling, so no temperature is sent.
      temperature=None,
      max_tokens=128000,
      api_keys=["selected-verifier-key"],
      base_url="https://api.openai.com/v1",
      supports_thinking=True,
      strict_enabled=False,
      thinking_level="HIGH",
      responses_reasoning_replay=False,
      supports_sampling=False,
  )


def test_gemini_verifier_without_public_api_key_is_rejected(tmp_path):
  _write_env(tmp_path, "")

  with (
      patch.dict("os.environ", {}, clear=True),
      patch(
          "multiverse.credentials.views.get_active_credential_snapshot",
          return_value=None,
      ),
      patch(
          "multiverse.providers.model_factory.get_active_credential_snapshot",
          return_value=None,
      ),
      patch("multiverse.verification.evaluator.PROJECT_ROOT", tmp_path),
      patch("multiverse.providers.model_factory.GeminiClient") as gemini_client,
      pytest.raises(APIKeyMissingError, match="API key for google is missing"),
  ):
    setup_llm_evaluator({}, evaluator_model="gemini_3_1_pro_high")

  gemini_client.assert_not_called()


@pytest.mark.parametrize(
    "selector", ("GEMINI_USE_VERTEX", "GOOGLE_GENAI_USE_VERTEXAI")
)
def test_gemini_verifier_rejects_vertex_selector(tmp_path, selector):
  _write_env(
      tmp_path,
      f"{selector}=true\nGEMINI_API_KEY=must-not-be-used\n",
  )

  with (
      patch.dict("os.environ", {}, clear=True),
      patch(
          "multiverse.credentials.views.get_active_credential_snapshot",
          return_value=None,
      ),
      patch(
          "multiverse.providers.model_factory.get_active_credential_snapshot",
          return_value=None,
      ),
      patch("multiverse.verification.evaluator.PROJECT_ROOT", tmp_path),
      patch("multiverse.providers.model_factory.GeminiClient") as gemini_client,
      pytest.raises(ValueError, match=selector),
  ):
    setup_llm_evaluator({}, evaluator_model="gemini_3_1_pro_high")

  gemini_client.assert_not_called()
