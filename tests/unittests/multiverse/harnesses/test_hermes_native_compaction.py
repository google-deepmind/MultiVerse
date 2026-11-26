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

"""Compare integrated compaction with the original pinned Hermes source.

Run inside the Hermes image with HERMES_UPSTREAM_SOURCE pointing to a
read-only checkout of the revision in docker/hermes-requirements.lock.
Only provider responses are stubbed; no external requests are made.
"""

from copy import deepcopy
import importlib.util
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

PREFIX_DETAIL = "multiverse.google_gemini_compaction_prefix.v1"


def _load_original(source_root, name):
  path = source_root / "agent" / f"{name}.py"
  spec = importlib.util.spec_from_file_location(f"hermes_original_{name}", path)
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module


@pytest.fixture(scope="module")
def native_modules():
  integrated = pytest.importorskip("agent.context_compressor")
  metadata = pytest.importorskip("agent.model_metadata")
  source = os.environ.get("HERMES_UPSTREAM_SOURCE")
  if not source:
    pytest.skip("Set HERMES_UPSTREAM_SOURCE to the pinned upstream checkout")
  source_root = Path(source)
  original_metadata = _load_original(source_root, "model_metadata")
  original = _load_original(source_root, "context_compressor")
  # The reference compressor must also use the unmodified estimator.
  original.estimate_messages_tokens_rough = (
      original_metadata.estimate_messages_tokens_rough
  )
  return integrated, original, metadata, original_metadata


def _history():
  messages = [
      {
          "role": "user" if i % 2 == 0 else "assistant",
          "content": f"message {i}: " + "x" * 20000,
      }
      for i in range(16)
  ]
  messages[2] = {
      "role": "assistant",
      "content": "Read a record",
      "tool_calls": [{
          "id": "call-1",
          "type": "function",
          "function": {"name": "read", "arguments": "{}"},
      }],
  }
  messages[3] = {
      "role": "tool",
      "tool_call_id": "call-1",
      "content": "IMPORTANT_MIDDLE_STATE_7319 " + "y" * 20000,
  }
  return messages


def _without_prefix_metadata(messages):
  result = deepcopy(messages)
  for message in result:
    if isinstance(message.get("reasoning_details"), list):
      message["reasoning_details"] = [
          detail
          for detail in message["reasoning_details"]
          if not (
              isinstance(detail, dict) and detail.get("type") == PREFIX_DETAIL
          )
      ]
  return result


@pytest.mark.parametrize("abort", [False, True])
@pytest.mark.parametrize(
    "content, finish_reason, fails",
    [
        ("A completed summary.", "stop", False),
        ("", "stop", False),
        (" \n\t", "stop", False),
        (None, "stop", False),
        ("An unfinished summary", "length", False),
        ("A summary with unknown finish metadata", "other", False),
        (None, None, True),
    ],
)
def test_compaction_preserves_native_summary_policy(
    native_modules, monkeypatch, abort, content, finish_reason, fails
):
  integrated, original, _, _ = native_modules
  outcomes = []
  for module in (original, integrated):
    requests = []

    def provider(**kwargs):
      requests.append(deepcopy(kwargs))
      if fails:
        raise ValueError("Fixture summary provider failure")
      return SimpleNamespace(
          choices=[
              SimpleNamespace(
                  finish_reason=finish_reason,
                  message=SimpleNamespace(content=content),
              )
          ]
      )

    monkeypatch.setattr(module, "call_llm", provider)
    compressor = module.ContextCompressor(
        model="moonshotai/kimi-k3",
        provider="openrouter",
        config_context_length=100000,
        protect_first_n=2,
        protect_last_n=2,
        threshold_percent=0.85,
        quiet_mode=True,
        abort_on_summary_failure=abort,
    )
    history = _history()
    before = deepcopy(history)
    passes = []
    # The immediate second attempt also checks native failure cooldown and
    # retry behavior. Force only the first attempt.
    for force in (True, False):
      result = compressor.compress(history, current_tokens=95000, force=force)
      passes.append({
          "messages": _without_prefix_metadata(result),
          "same_object": result is history,
          "aborted": compressor._last_compress_aborted,
          "fallback": compressor._last_summary_fallback_used,
          "dropped": compressor._last_summary_dropped_count,
          "error": compressor._last_summary_error,
          "previous_summary": compressor._previous_summary,
          "cooldown_active": compressor._summary_failure_cooldown_until > 0,
          "provider_calls": len(requests),
      })
    assert history == before
    assert requests, "Fixture must reach native summary generation"
    outcomes.append((passes, requests))
  assert outcomes[1] == outcomes[0]


@pytest.mark.parametrize("stored_reasoning_only", [False, True])
def test_estimates_drop_only_definite_storage_duplicates(
    native_modules, stored_reasoning_only
):
  _, _, integrated, original = native_modules
  message = {
      "role": "assistant",
      "content": "Visible answer",
      "reasoning": "r" * 4000,
      "reasoning_content": "r" * 4000,
      "reasoning_details": [{"type": "reasoning.text", "text": "r" * 4000}],
      "finish_reason": "stop",
  }
  if stored_reasoning_only:
    del message["reasoning_content"]
  before = deepcopy(message)
  expected = deepcopy(message)
  del expected["finish_reason"]
  if not stored_reasoning_only:
    del expected["reasoning"]
  # A stored `reasoning` field must still contribute: the active provider may
  # promote it to reasoning_content. Only its definite duplicate is excluded.
  assert integrated.estimate_messages_tokens_rough([message]) == (
      original.estimate_messages_tokens_rough([expected])
  )
  assert message == before


def test_only_added_prefix_metadata_is_excluded_from_estimates(native_modules):
  _, _, integrated, original = native_modules
  message = {
      "role": "assistant",
      "content": "Context summary. Original model text.",
      "reasoning_details": [{"type": "reasoning.text", "text": "reasoning"}],
  }
  annotated = deepcopy(message)
  annotated["reasoning_details"].append(
      {"type": PREFIX_DETAIL, "prefixes": ["Context summary. "]}
  )
  before = deepcopy(annotated)
  assert integrated.estimate_messages_tokens_rough([annotated]) == (
      original.estimate_messages_tokens_rough([message])
  )
  assert annotated == before
