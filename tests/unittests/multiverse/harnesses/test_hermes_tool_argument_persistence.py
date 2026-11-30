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

"""Regressions for exact native Hermes tool-call persistence."""

import os
import sys
from types import SimpleNamespace

import pytest

_REPO_ROOT = os.path.abspath(
    os.path.join(os.path.dirname(__file__), *([".."] * 4))
)
sys.path.insert(0, os.path.join(_REPO_ROOT, "docker/patches/hermes"))

from multiverse_hermes_patches import tool_argument_persistence  # noqa: E402


def _raw_call(name: str, arguments: str):
  return SimpleNamespace(
      function=SimpleNamespace(
          name=name,
          arguments=arguments,
      )
  )


def test_restores_exact_arguments_without_changing_other_persisted_content():
  exact = '{"am_pm_or_unknown":"AM","phone":"+447824193675"}'
  assistant_message = SimpleNamespace(
      tool_calls=[_raw_call("mcp_multiverse_reminders_create", exact)]
  )
  persisted = {
      "content": "the assistant text remains independently redacted",
      "tool_calls": [{
          "function": {
              "name": "mcp_multiverse_reminders_create",
              "arguments": '{"***":"AM","phone":"+447****3675"}',
          }
      }],
  }

  result = tool_argument_persistence._restore_exact_tool_arguments(
      persisted, assistant_message
  )

  assert result["tool_calls"][0]["function"]["arguments"] == exact
  assert result["content"] == (
      "the assistant text remains independently redacted"
  )


@pytest.mark.parametrize(
    "persisted_calls,raw_calls",
    [
        ([], [_raw_call("a", "{}")]),
        (
            [{"function": {"name": "different", "arguments": "{}"}}],
            [_raw_call("a", "{}")],
        ),
        (
            [{"function": {"name": "a", "arguments": "{}"}}],
            [_raw_call("a", {"not": "the pinned string shape"})],
        ),
    ],
)
def test_fails_closed_on_upstream_persistence_shape_drift(
    persisted_calls, raw_calls
):
  with pytest.raises(RuntimeError, match="persistence shape changed"):
    tool_argument_persistence._restore_exact_tool_arguments(
        {"tool_calls": persisted_calls},
        SimpleNamespace(tool_calls=raw_calls),
    )


def test_no_tool_calls_is_unchanged():
  persisted = {"content": "done"}
  assert (
      tool_argument_persistence._restore_exact_tool_arguments(
          persisted, SimpleNamespace(tool_calls=None)
      )
      is persisted
  )
