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

"""Validate assistant-message boundaries explicitly recorded in gold steps.

An annotated message is one AGENT text step followed by its full, consecutive
function-call batch. This module never infers boundaries for steps without an
assistant_message_id. Steps are the step dictionaries of the task JSON;
grouping does not modify them.
"""

from __future__ import annotations

from collections.abc import Mapping
from collections.abc import Sequence
from typing import Any

STEP_KINDS = (
    "text",
    "code",
    "thought",
    "function_call",
    "function_call_response",
)


def gold_step_kind(step: Mapping[str, Any]) -> str | None:
  """Return the kind of a step, independently of dictionary field order."""
  kinds = [kind for kind in STEP_KINDS if kind in step]
  if len(kinds) > 1:
    raise ValueError("Gold step contains more than one step kind")
  return kinds[0] if kinds else None


def _message_id(step: Mapping[str, Any]) -> int | None:
  if "assistant_message_id" not in step:
    return None
  value = step["assistant_message_id"]
  if type(value) is not int or not 1 <= value <= 2**32 - 1:
    raise ValueError("assistant_message_id must be a positive uint32")
  return value


def gold_message_groups(
    steps: Sequence[Mapping[str, Any]],
) -> dict[int, tuple[int, ...]]:
  """Return validated message IDs mapped to their zero-based step indices.

  Every marked group must contain an AGENT text step and at least one call.
  All consecutive calls following that text must share its ID; splitting a
  batch is invalid. Unmarked steps are never merged or assigned implicit IDs.
  """
  groups: dict[int, list[int]] = {}
  for index, step in enumerate(steps):
    message_id = _message_id(step)
    if message_id is not None:
      groups.setdefault(message_id, []).append(index)

  for message_id, indices in groups.items():
    start, end = indices[0], indices[-1]
    if len(indices) != end - start + 1:
      raise ValueError(
          f"Assistant message {message_id} is not contiguous (steps {indices})"
      )
    if len(indices) < 2 or gold_step_kind(steps[start]) != "text":
      raise ValueError(
          f"Assistant message {message_id} must start with AGENT text and calls"
      )
    text = steps[start]["text"]
    role, content = text.get("role"), text.get("content", "")
    if role != "AGENT" or not content.strip():
      raise ValueError(
          f"Assistant message {message_id} must start with nonempty AGENT text"
      )
    if any(gold_step_kind(steps[i]) != "function_call" for i in indices[1:]):
      raise ValueError(
          f"Assistant message {message_id} crosses a non-call step"
      )
    if (
        end + 1 < len(steps)
        and gold_step_kind(steps[end + 1]) == "function_call"
    ):
      raise ValueError(
          f"Assistant message {message_id} does not include its complete call"
          " batch"
      )

  return {message_id: tuple(indices) for message_id, indices in groups.items()}
