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

"""Tests for multiverse.providers.terminal_outcome."""

import json
from types import SimpleNamespace
import warnings

from google.genai import types
import pytest

from multiverse.exceptions import ScoreableModelError
from multiverse.exceptions import UnscoredExecutionError
from multiverse.providers.gemini_client import GeminiClient
from multiverse.providers.messages import AIMessage
from multiverse.providers.messages import messages_from_dict
from multiverse.providers.messages import messages_to_dict
from multiverse.providers.terminal_outcome import enforce_message_terminal_outcome
from multiverse.providers.terminal_outcome import is_normal_terminal_outcome
from multiverse.providers.terminal_outcome import terminal_outcome


@pytest.mark.parametrize(
    ("source", "status"),
    (
        ("anthropic", "end_turn"),
        ("anthropic", "tool_use"),
        ("gemini", "STOP"),
        ("openai_chat", "stop"),
        ("openai_chat", "tool_calls"),
        ("openai_responses", "completed"),
    ),
)
def test_known_normal_terminal_statuses_pass(source, status):
  message = AIMessage(
      content="ok",
      terminal_outcome=terminal_outcome(source=source, status=status),
  )

  enforce_message_terminal_outcome(message)


@pytest.mark.parametrize(
    ("record", "expected"),
    (
        (terminal_outcome(source="hermes", status="completed"), True),
        (terminal_outcome(source="openclaw", status="completed"), True),
        (terminal_outcome(source="opencode", status="completed"), True),
        (terminal_outcome(source="openhands", status="completed"), True),
        (terminal_outcome(source="gemini", status="safety"), False),
        (None, False),
        ({"source": "unknown", "status": "completed"}, False),
    ),
)
def test_is_normal_terminal_outcome_requires_valid_source_evidence(
    record, expected
):
  assert is_normal_terminal_outcome(record) is expected


@pytest.mark.parametrize(
    ("source", "status", "detail_code", "error_kind"),
    (
        ("openai_responses", "incomplete", None, "terminal_status_incomplete"),
        ("openai_responses", "failed", "server_error", "model_call_failed"),
        ("openai_responses", "cancelled", None, "model_call_cancelled"),
        ("openai_chat", None, None, "terminal_status_missing"),
        (
            "gemini",
            "NEW_FUTURE_REASON",
            None,
            "terminal_status_new_future_reason",
        ),
    ),
)
def test_non_normal_or_unknown_terminal_statuses_are_unscored(
    source, status, detail_code, error_kind
):
  message = AIMessage(
      content="provider returned partial text",
      terminal_outcome=terminal_outcome(
          source=source, status=status, detail_code=detail_code
      ),
  )

  with pytest.raises(UnscoredExecutionError) as raised:
    enforce_message_terminal_outcome(message)

  assert raised.value.error_kind == error_kind


@pytest.mark.parametrize(
    ("source", "status", "detail_code", "error_kind"),
    (
        ("anthropic", "refusal", None, "policy_block"),
        ("gemini", "SAFETY", None, "policy_block"),
        ("gemini", "SAFETY", "error_message_present", "policy_block"),
        ("gemini", "MAX_TOKENS", None, "output_limit"),
        ("gemini", "MAX_TOKENS", "error_message_present", "output_limit"),
        ("openai_chat", "length", None, "output_limit"),
        ("openai_responses", "incomplete", "max_output_tokens", "output_limit"),
    ),
)
def test_policy_and_output_limit_terminations_are_scoreable_failures(
    source, status, detail_code, error_kind
):
  message = AIMessage(
      content="provider returned partial text",
      terminal_outcome=terminal_outcome(
          source=source, status=status, detail_code=detail_code
      ),
  )

  with pytest.raises(ScoreableModelError) as raised:
    enforce_message_terminal_outcome(message)

  assert raised.value.error_kind == error_kind


def test_normal_status_with_error_detail_is_unresolved():
  message = AIMessage(
      content="partial",
      terminal_outcome=terminal_outcome(
          source="openai_responses",
          status="completed",
          detail_code="server_error",
      ),
  )

  with pytest.raises(UnscoredExecutionError) as raised:
    enforce_message_terminal_outcome(message)

  assert raised.value.error_kind == "terminal_metadata_conflict"


@pytest.mark.parametrize(
    "status",
    ("MALFORMED_FUNCTION_CALL", "UNEXPECTED_TOOL_CALL", "MALFORMED_RESPONSE"),
)
def test_explicit_gemini_malformed_response_remains_scoreable(status):
  message = AIMessage(
      content="",
      terminal_outcome=terminal_outcome(source="gemini", status=status),
  )

  with pytest.raises(ScoreableModelError) as raised:
    enforce_message_terminal_outcome(message)

  assert raised.value.error_kind == "malformed"


def test_new_gemini_malformed_response_survives_sdk_parser_and_saved_logs():
  # The provider already emits this documented status while the pinned SDK
  # still warns that it is unknown. Preserve it through the actual SDK types.
  with warnings.catch_warnings():
    warnings.filterwarnings(
        "ignore", message="MALFORMED_RESPONSE is not a valid FinishReason"
    )
    response = types.GenerateContentResponse.model_validate({
        "candidates": [{
            "content": {"role": "model", "parts": []},
            "finish_reason": "MALFORMED_RESPONSE",
        }]
    })
  parsed = object.__new__(GeminiClient)._parse_gemini_response(response)
  restored = messages_from_dict(
      json.loads(json.dumps(messages_to_dict([parsed])))
  )[0]
  assert restored.terminal_outcome["status"] == "malformed_response"
  with pytest.raises(ScoreableModelError) as raised:
    enforce_message_terminal_outcome(restored)
  assert raised.value.error_kind == "malformed"


@pytest.mark.parametrize("detail", ["policy_block", "candidate_count_invalid"])
def test_malformed_response_with_conflicting_evidence_stays_unscored(detail):
  message = AIMessage(
      content="",
      terminal_outcome=terminal_outcome(
          source="gemini", status="MALFORMED_RESPONSE", detail_code=detail
      ),
  )
  with pytest.raises(UnscoredExecutionError) as raised:
    enforce_message_terminal_outcome(message)
  assert raised.value.error_kind == "terminal_metadata_conflict"


@pytest.mark.parametrize(
    ("status", "detail_code"),
    (
        ("context_window_exceeded", None),
        ("model_context_window_exceeded", None),
    ),
)
def test_structured_context_exhaustion_remains_scoreable(status, detail_code):
  message = AIMessage(
      content="",
      terminal_outcome=terminal_outcome(
          source="openai_responses",
          status=status,
          detail_code=detail_code,
      ),
  )

  with pytest.raises(ScoreableModelError) as raised:
    enforce_message_terminal_outcome(message)

  assert raised.value.error_kind == "context_window"


@pytest.mark.parametrize("status", ("stop", None))
def test_structured_refusal_is_policy_block_even_without_error_status(status):
  message = AIMessage(
      content="",
      terminal_outcome=terminal_outcome(
          source="openai_chat", status=status, detail_code="refusal"
      ),
  )

  with pytest.raises(ScoreableModelError) as raised:
    enforce_message_terminal_outcome(message)

  assert raised.value.error_kind == "policy_block"


@pytest.mark.parametrize(
    "status",
    (
        "SPII",
        "IMAGE_SAFETY",
        "IMAGE_PROHIBITED_CONTENT",
        "IMAGE_RECITATION",
    ),
)
def test_all_installed_gemini_safety_finish_reasons_are_scoreable(status):
  message = AIMessage(
      content="",
      terminal_outcome=terminal_outcome(source="gemini", status=status),
  )

  with pytest.raises(ScoreableModelError) as raised:
    enforce_message_terminal_outcome(message)

  assert raised.value.error_kind == "policy_block"


def test_model_authored_error_words_have_no_terminal_authority():
  message = AIMessage(content="429 service unavailable")

  enforce_message_terminal_outcome(message)


def test_missing_terminal_record_fails_closed_when_client_requires_it():
  message = AIMessage(content="ordinary-looking body")

  with pytest.raises(UnscoredExecutionError) as raised:
    enforce_message_terminal_outcome(message, required=True)

  assert raised.value.error_kind == "terminal_metadata_missing"


def test_malformed_terminal_record_fails_closed():
  message = SimpleNamespace(
      terminal_outcome={"source": "gemini", "status": "STOP", "text": "x"}
  )

  with pytest.raises(UnscoredExecutionError, match="terminal metadata"):
    enforce_message_terminal_outcome(message)
