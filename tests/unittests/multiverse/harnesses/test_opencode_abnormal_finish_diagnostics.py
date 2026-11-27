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

"""Bounded evidence for OpenCode terminal finishes other than ``stop``."""

from __future__ import annotations

import json

import pytest

from multiverse.exceptions import ScoreableModelError
from multiverse.execution.engine import termination_reason_from_error_text
from multiverse.harnesses.opencode.backend import _bounded_abnormal_finish_diagnostic
from tests.unittests.multiverse.harnesses.test_opencode_terminal_envelope import _Client
from tests.unittests.multiverse.harnesses.test_opencode_terminal_envelope import _Response
from tests.unittests.multiverse.harnesses.test_opencode_terminal_envelope import _runtime
from tests.unittests.multiverse.harnesses.test_opencode_terminal_envelope import _terminal

_TOKENS = {
    "total": 61234,
    "input": 59000,
    "output": 2200,
    "reasoning": 34,
    "cache": {"read": 4096, "write": 0},
}


def _length_payload(*, finish="length", text="I'll check", parts=None):
  payload = _terminal(
      finish=finish,
      parts=parts
      if parts is not None
      else [
          {"type": "step-start", "snapshot": "abc123"},
          {"type": "text", "text": text},
          {
              "type": "step-finish",
              "reason": finish,
              "snapshot": "def456",
              "cost": 0.0123,
              "tokens": _TOKENS,
          },
      ],
  )
  payload["info"].update({
      "providerID": "openai",
      "modelID": "gpt-6.1-sol",
      "tokens": _TOKENS,
      "cost": 0.0123,
      "time": {"created": 1_000, "completed": 4_250},
  })
  return payload


def _raise(payload):
  runtime = _runtime("gpt_6_1_sol")
  with pytest.raises(ScoreableModelError) as raised:
    runtime.execute("hello", request_client=_Client(_Response(payload)))
  return runtime, raised.value


def test_zero_usage_empty_length_keeps_existing_scoreable_classification():
  zero = {
      "input": 0,
      "output": 0,
      "reasoning": 0,
      "total": 0,
      "cache": {"read": 0, "write": 0},
  }
  payload = _length_payload(
      text="",
      parts=[
          {"type": "step-start"},
          {"type": "step-finish", "reason": "length", "tokens": zero},
      ],
  )
  payload["info"]["tokens"] = zero
  runtime, error = _raise(payload)
  assert error.error_kind == "output_limit"
  assert runtime.last_response_diagnostics["model_termination"] == "length"


def test_length_finish_records_tokens_steps_and_text_size_only(capsys):
  runtime, error = _raise(_length_payload())

  assert error.error_kind == "output_limit"
  diagnostic = runtime.last_response_diagnostics["abnormal_finish"]
  assert diagnostic["finish"] == "length"
  assert diagnostic["error_name"] is None
  assert diagnostic["provider_id"] == "openai"
  assert diagnostic["model_id"] == "gpt-6.1-sol"
  assert diagnostic["duration_ms"] == 3250
  assert diagnostic["tokens"] == {
      "input": 59000,
      "output": 2200,
      "reasoning": 34,
      "total": 61234,
      "cache_read": 4096,
      "cache_write": 0,
  }
  assert diagnostic["cost"] == 0.0123
  assert diagnostic["part_sequence"] == ["step-start", "text", "step-finish"]
  assert diagnostic["parts"]["observed"] == 3
  assert diagnostic["step_finishes"] == [{
      "reason": "length",
      "tokens": diagnostic["tokens"],
      "cost": 0.0123,
  }]
  assert diagnostic["text"]["parts"] == 1
  assert diagnostic["text"]["chars"] == len("I'll check")
  assert "preview" not in diagnostic["text"]
  assert "I'll check" not in json.dumps(diagnostic)
  assert diagnostic["tool_statuses"]["completed"] == 0
  # Snapshot hashes are workspace state, not response evidence.
  assert "abc123" not in json.dumps(diagnostic)

  out = capsys.readouterr().out
  assert "OpenCode abnormal finish diagnostic: " in out
  assert '"output": 2200' in out

  # The persisted termination error carries count-only evidence and still
  # classifies by its canonical prefix.
  detail = str(error)
  assert detail.startswith("OpenCode source reported terminal finish 'length'")
  assert "input=59000,output=2200,reasoning=34" in detail
  assert "parts step-start,text,step-finish" in detail
  assert "duration_ms=3250" in detail
  assert "I'll check" not in detail
  assert (
      termination_reason_from_error_text(f"output limit: {detail}")
      == "output_limit"
  )


def test_content_filter_finish_records_diagnostic():
  runtime, error = _raise(_length_payload(finish="content-filter"))

  assert error.error_kind == "content_filter"
  diagnostic = runtime.last_response_diagnostics["abnormal_finish"]
  assert diagnostic["finish"] == "content-filter"
  assert diagnostic["step_finishes"][0]["reason"] == "content-filter"
  assert "output=2200" in str(error)


def test_diagnostic_is_bounded_and_excludes_private_content(capsys):
  tail_secret = "TAIL_SECRET_BEYOND_PREVIEW"
  reasoning_secret = "REASONING_SECRET"
  tool_secret = "TOOL_ARGUMENT_SECRET"
  model_text = "json decode error " + "x" * 5000 + tail_secret
  parts = [
      {"type": "step-start"},
      {"type": "text", "text": model_text},
      {
          "type": "reasoning",
          "text": reasoning_secret,
          "metadata": {
              "openai": {"reasoningEncryptedContent": "ENCRYPTED_BLOB_SECRET"}
          },
      },
      {
          "type": "tool",
          "tool": "multiverse_secret_tool_name",
          "state": {"status": "completed", "input": {"q": tool_secret}},
      },
      {"type": "tool", "state": {"status": ["unhashable"]}},
      {"type": "future-part", "payload": tool_secret},
  ]
  parts += [
      {"type": "step-finish", "reason": "length", "tokens": _TOKENS}
      for _ in range(70)
  ]

  runtime, error = _raise(_length_payload(parts=parts))

  diagnostic = runtime.last_response_diagnostics["abnormal_finish"]
  text = diagnostic["text"]
  assert "preview" not in text
  assert text["chars"] == len(model_text)
  assert len(text["sha256"]) == 64
  assert diagnostic["reasoning"] == {"parts": 1, "chars": len(reasoning_secret)}
  assert diagnostic["tool_statuses"] == {
      "pending": 0,
      "running": 0,
      "completed": 1,
      "error": 0,
      "other": 1,
  }
  assert len(diagnostic["part_sequence"]) == 16
  assert diagnostic["part_sequence"][5] == "other"
  assert diagnostic["part_sequence_truncated"] is True
  assert len(diagnostic["step_finishes"]) == 4
  assert diagnostic["step_finishes_truncated"] is True
  assert diagnostic["parts"]["observed"] == 64
  assert diagnostic["parts"]["truncated"] is True

  serialized = json.dumps(runtime.last_response_diagnostics) + str(error)
  out = capsys.readouterr().out
  for secret in (
      tail_secret,
      reasoning_secret,
      tool_secret,
      "multiverse_secret_tool_name",
      "future-part",
      "ENCRYPTED_BLOB_SECRET",
  ):
    assert secret not in serialized
    assert secret not in out
  # Model prose never reaches the error text, so it cannot steer the
  # text-based termination-reason fallback.
  assert "json decode error" not in str(error)
  assert (
      termination_reason_from_error_text(f"output limit: {error}")
      == "output_limit"
  )


def test_output_length_error_variant_records_diagnostic():
  payload = _length_payload(finish=None)
  payload["info"]["error"] = {"name": "MessageOutputLengthError", "data": {}}

  runtime, error = _raise(payload)

  assert error.error_kind == "output_limit"
  diagnostic = runtime.last_response_diagnostics["abnormal_finish"]
  assert diagnostic["finish"] is None
  assert diagnostic["error_name"] == "MessageOutputLengthError"
  assert "output=2200" in str(error)


def test_other_finish_records_diagnostic():
  runtime, error = _raise(_length_payload(finish="other"))

  assert error.error_kind == "malformed"
  diagnostic = runtime.last_response_diagnostics["abnormal_finish"]
  assert diagnostic["finish"] == "other"
  assert diagnostic["tokens"]["output"] == 2200


def test_stop_finish_records_no_abnormal_diagnostic(capsys):
  runtime = _runtime("gpt_6_1_sol")
  result = runtime.execute(
      "hello",
      request_client=_Client(_Response(_length_payload(finish="stop"))),
  )

  assert result == "I'll check"
  assert "abnormal_finish" not in runtime.last_response_diagnostics
  assert "abnormal finish" not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("info", "parts"),
    [
        (None, None),
        ("info", "parts"),
        (
            {
                "finish": "provider said private content",
                "tokens": {"input": True, "output": "7", "cache": "x"},
                "time": {"created": "a", "completed": 2},
                "error": "not-a-dict",
                "cost": float("nan"),
            },
            [
                None,
                {"type": ["unhashable"]},
                {"type": "step-finish", "tokens": [], "reason": {"x": 1}},
                {"type": "text", "text": 5},
            ],
        ),
    ],
)
def test_malformed_shapes_never_raise_or_copy_unsafe_values(info, parts):
  diagnostic = _bounded_abnormal_finish_diagnostic(info, parts)

  assert "diagnostic_error" not in diagnostic
  assert "provider said" not in json.dumps(diagnostic)
  if isinstance(info, dict):
    assert diagnostic["finish"] == "other"
    assert diagnostic["tokens"]["input"] is None
    assert diagnostic["tokens"]["output"] is None
    assert diagnostic["cost"] is None
    assert diagnostic["duration_ms"] is None
    assert diagnostic["step_finishes"] == [
        {"reason": "other", "tokens": None, "cost": None}
    ]
    assert diagnostic["part_sequence"] == ["other", "step-finish", "text"]
    assert diagnostic["text"]["parts"] == 0
