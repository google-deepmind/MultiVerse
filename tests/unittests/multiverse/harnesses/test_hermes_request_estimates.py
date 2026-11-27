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

"""Request-size estimates must not count Hermes's stored reasoning twice."""

from copy import deepcopy
from types import SimpleNamespace

import pytest


@pytest.fixture
def native():
  metadata = pytest.importorskip("agent.model_metadata")
  runtime = pytest.importorskip("agent.agent_runtime_helpers")
  return metadata, runtime


def _request_message(runtime, message, *, thinking_pad=False):
  """Use native reasoning replay, then the main loop's universal removals."""
  agent = SimpleNamespace(_needs_thinking_reasoning_pad=lambda: thinking_pad)
  outgoing = deepcopy(message)
  runtime.copy_reasoning_content_for_api(agent, message, outgoing)
  for key in ("reasoning", "finish_reason", "_thinking_prefill"):
    outgoing.pop(key, None)
  return outgoing


@pytest.mark.parametrize("explicit_reasoning", ["r" * 4000, ""])
def test_explicit_reasoning_matches_native_request_fields(
    native, explicit_reasoning
):
  metadata, runtime = native
  message = {
      "role": "assistant",
      "content": "Read the record.",
      "reasoning": "Storage-only duplicate" * 1000,
      "reasoning_content": explicit_reasoning,
      "reasoning_details": [{
          "type": "reasoning.text",
          "text": "Provider-owned reasoning" * 200,
          "signature": "opaque-signature",
      }],
      "finish_reason": "tool_calls",
      "_thinking_prefill": False,
      "tool_calls": [{
          "id": "call-1",
          "type": "function",
          "function": {"name": "read", "arguments": '{"id":1}'},
      }],
  }
  before = deepcopy(message)
  outgoing = _request_message(runtime, message)
  assert outgoing["reasoning_content"] == explicit_reasoning
  assert outgoing["reasoning_details"] == message["reasoning_details"]
  assert metadata.estimate_messages_tokens_rough([message]) == (
      metadata.estimate_messages_tokens_rough([outgoing])
  )
  without_details = {
      k: v for k, v in outgoing.items() if k != "reasoning_details"
  }
  assert metadata.estimate_messages_tokens_rough([outgoing]) > (
      metadata.estimate_messages_tokens_rough([without_details]) + 900
  )
  assert message == before


@pytest.mark.parametrize("include_null", [False, True])
def test_stored_reasoning_is_not_lost_when_native_replay_promotes_it(
    native, include_null
):
  metadata, runtime = native
  reasoning = "Stored reasoning. " * 1000
  message = {"role": "assistant", "content": "", "reasoning": reasoning}
  if include_null:
    message["reasoning_content"] = None
  before = deepcopy(message)
  outgoing = _request_message(runtime, message)
  assert outgoing["reasoning_content"] == reasoning
  stored_estimate = metadata.estimate_messages_tokens_rough([message])
  outgoing_estimate = metadata.estimate_messages_tokens_rough([outgoing])
  # Retaining the `reasoning` key without guessing the active provider changes
  # only small key/null overhead, not the reasoning text's contribution.
  assert abs(stored_estimate - outgoing_estimate) <= 10
  assert stored_estimate >= len(reasoning) // 4
  assert message == before


def test_stored_tool_reasoning_remains_conservative_for_padding_providers(
    native,
):
  metadata, runtime = native
  message = {
      "role": "assistant",
      "content": "Read the record.",
      "reasoning": "Reasoning from a prior provider. " * 1000,
      "tool_calls": [
          {"id": "call-1", "function": {"name": "read", "arguments": "{}"}}
      ],
  }
  outgoing = _request_message(runtime, message, thinking_pad=True)
  assert outgoing["reasoning_content"] == " "
  # This message-only estimator deliberately does not guess the active
  # provider's cross-provider-history defense. It remains an upper estimate.
  assert metadata.estimate_messages_tokens_rough([message]) > (
      metadata.estimate_messages_tokens_rough([outgoing]) + 7000
  )


def test_empty_explicit_reasoning_wins_even_when_provider_pads_it(native):
  metadata, runtime = native
  message = {
      "role": "assistant",
      "content": "",
      "reasoning": "Discarded stored reasoning" * 1000,
      "reasoning_content": "",
  }
  outgoing = _request_message(runtime, message, thinking_pad=True)
  assert outgoing["reasoning_content"] == " "
  # Unknown provider padding can add one character, not the stored reasoning.
  assert (
      abs(
          metadata.estimate_messages_tokens_rough([message])
          - metadata.estimate_messages_tokens_rough([outgoing])
      )
      <= 1
  )


def test_nonassistant_storage_fields_do_not_add_request_tokens(native):
  metadata, runtime = native
  message = {
      "role": "user",
      "content": "Read the record.",
      "reasoning": "Not an assistant reasoning field" * 100,
      "finish_reason": "stop",
      "_thinking_prefill": True,
  }
  assert metadata.estimate_messages_tokens_rough([message]) == (
      metadata.estimate_messages_tokens_rough(
          [_request_message(runtime, message)]
      )
  )


def test_duplicate_storage_reasoning_does_not_trigger_early_compaction(native):
  metadata, runtime = native
  context = pytest.importorskip("agent.context_compressor")
  reasoning = "Reason about the fictional local lookup. " * 50
  message = {
      "role": "assistant",
      "content": "Recorded.",
      "reasoning": reasoning,
      "reasoning_content": reasoning,
      "reasoning_details": [{
          "type": "reasoning.text",
          "text": reasoning,
          "format": "unknown",
          "index": 0,
      }],
      "finish_reason": "stop",
  }
  history = [
      item
      for _ in range(800)
      for item in (
          {"role": "user", "content": "Continue the offline test."},
          message,
      )
  ]
  outgoing = [_request_message(runtime, item) for item in history]
  corrected = metadata.estimate_request_tokens_rough(history)
  assert corrected == metadata.estimate_request_tokens_rough(outgoing)
  # Stock Hermes's char/4 rule counts both reasoning fields.
  stock_estimate = (sum(len(str(item)) for item in history) + 3) // 4
  compressor = context.ContextCompressor(
      model="moonshotai/kimi-k3",
      provider="openrouter",
      config_context_length=1048576,
      threshold_percent=0.85,
      quiet_mode=True,
  )
  assert corrected < compressor.threshold_tokens < stock_estimate
  assert not compressor.should_compress(corrected)
  assert compressor.should_compress(stock_estimate)
