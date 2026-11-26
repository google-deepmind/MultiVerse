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

"""Canonical whole-turn evidence shared by external harness backends."""

from __future__ import annotations

import copy
import dataclasses
from typing import Any
from typing import Mapping


def _required_text(record: Mapping[str, Any], key: str) -> str:
  value = record.get(key)
  if not isinstance(value, str) or not value:
    raise ValueError(f"semantic call {key} must be a non-empty string")
  return value


@dataclasses.dataclass(frozen=True)
class SemanticCall:
  """One scorer-visible MultiVerse call and its paired trusted result."""

  name: str
  args: Mapping[str, Any]
  id: str
  result: Any

  @classmethod
  def from_mapping(cls, record: object) -> "SemanticCall":
    if not isinstance(record, Mapping):
      raise ValueError("semantic call must be an object")
    args = record.get("args")
    if not isinstance(args, Mapping):
      raise ValueError("semantic call args must be an object")
    if "result" not in record:
      raise ValueError("semantic call must carry a paired result")
    return cls(
        name=_required_text(record, "name"),
        args=copy.deepcopy(args),
        id=_required_text(record, "id"),
        result=copy.deepcopy(record["result"]),
    )

  def as_tool_call(self) -> dict:
    return {
        "name": self.name,
        "args": copy.deepcopy(self.args),
        "id": self.id,
    }


@dataclasses.dataclass(frozen=True)
class NativeActivity:
  """Harness-native audit evidence that is not a semantic MultiVerse call."""

  name: str
  args: Any
  id: str
  result: Any
  result_order: int | None = None
  result_after_semantic_batch: int | None = None

  @classmethod
  def from_mapping(cls, record: object) -> "NativeActivity":
    if not isinstance(record, Mapping):
      raise ValueError("native activity must be an object")
    name = record.get("name", "")
    activity_id = record.get("id", "")
    if not isinstance(name, str) or not isinstance(activity_id, str):
      raise ValueError("native activity name/id must be strings")
    result_order = record.get("result_order")
    result_after_semantic_batch = record.get("result_after_semantic_batch")
    if result_order is not None and (
        type(result_order) is not int or result_order < 0
    ):
      raise ValueError("native activity result order is invalid")
    if result_after_semantic_batch is not None and (
        type(result_after_semantic_batch) is not int
        or result_after_semantic_batch < -1
    ):
      raise ValueError("native activity result boundary is invalid")
    return cls(
        name=name,
        args=copy.deepcopy(record.get("args")),
        id=activity_id,
        result=copy.deepcopy(record.get("result", "")),
        result_order=result_order,
        result_after_semantic_batch=result_after_semantic_batch,
    )

  def as_content_block(self) -> dict:
    return {
        "type": "native_activity",
        "tool_name": self.name,
        "arguments": copy.deepcopy(self.args),
        "result": copy.deepcopy(self.result),
        "native_call_id": self.id,
        "counted_as_tool_call": False,
    }

  def as_invocation_block(self) -> dict:
    return {
        "type": "native_activity",
        "phase": "invocation",
        "tool_name": self.name,
        "arguments": copy.deepcopy(self.args),
        "native_call_id": self.id,
        "counted_as_tool_call": False,
    }

  def as_result_block(self) -> dict:
    return {
        "type": "native_activity",
        "phase": "result",
        "tool_name": self.name,
        "result": copy.deepcopy(self.result),
        "native_call_id": self.id,
        "counted_as_tool_call": False,
    }


@dataclasses.dataclass(frozen=True)
class HarnessTurn:
  """One native assistant turn plus its canonical semantic call groups."""

  narration: str
  reasoning: str
  semantic_call_groups: tuple[tuple[SemanticCall, ...], ...]
  native_activity: tuple[NativeActivity, ...]
  native_turn_id: str | None = None
  native_turn_index: int | None = None

  @classmethod
  def from_mapping(cls, record: object) -> "HarnessTurn":
    if not isinstance(record, Mapping):
      raise ValueError("harness turn must be an object")
    narration = record.get("narration") or ""
    reasoning = record.get("text") or ""
    if not isinstance(narration, str) or not isinstance(reasoning, str):
      raise ValueError("harness turn narration/reasoning must be strings")

    raw_calls = record.get("calls")
    if not isinstance(raw_calls, list):
      raise ValueError("harness turn calls must be a list")
    calls = tuple(SemanticCall.from_mapping(call) for call in raw_calls)
    calls_by_id = {call.id: call for call in calls}
    if len(calls_by_id) != len(calls):
      raise ValueError("semantic call ids must be unique within a turn")

    raw_groups = record.get("semantic_call_groups")
    if raw_groups is None:
      groups = (calls,)
    else:
      if not isinstance(raw_groups, list):
        raise ValueError("semantic call groups must be a list")
      canonical_groups = []
      for raw_group in raw_groups:
        if not isinstance(raw_group, list):
          raise ValueError("each semantic call group must be a list")
        group = []
        for raw_call in raw_group:
          grouped_call = SemanticCall.from_mapping(raw_call)
          canonical_call = calls_by_id.get(grouped_call.id)
          if canonical_call is None or grouped_call != canonical_call:
            raise ValueError(
                "semantic call groups must not alter their turn calls"
            )
          group.append(canonical_call)
        canonical_groups.append(tuple(group))
      groups = tuple(canonical_groups)
      if not groups and record.get("native_turn_index") is None:
        groups = ((),)
      grouped_ids = [call.id for group in groups for call in group]
      if len(grouped_ids) != len(calls) or set(grouped_ids) != set(calls_by_id):
        raise ValueError(
            "semantic call groups must contain every turn call exactly once"
        )

    call_ids = [call.id for group in groups for call in group]
    if len(call_ids) != len(set(call_ids)):
      raise ValueError("semantic call ids must be unique within a turn")

    raw_activity = record.get("native_activity", [])
    if not isinstance(raw_activity, list):
      raise ValueError("native activity must be a list")
    native_activity = tuple(
        NativeActivity.from_mapping(activity) for activity in raw_activity
    )

    native_turn_id = record.get("native_turn_id")
    if native_turn_id is not None and (
        not isinstance(native_turn_id, str) or not native_turn_id
    ):
      raise ValueError("native turn id must be None or a non-empty string")
    if len(groups) > 1 and native_turn_id is None:
      raise ValueError("split semantic groups require a native turn id")

    native_turn_index = record.get("native_turn_index")
    if native_turn_index is not None and (
        type(native_turn_index) is not int or native_turn_index < 0
    ):
      raise ValueError("native turn index must be None or a non-negative int")

    return cls(
        narration=narration,
        reasoning=reasoning,
        semantic_call_groups=groups,
        native_activity=native_activity,
        native_turn_id=native_turn_id,
        native_turn_index=native_turn_index,
    )

  @property
  def semantic_calls(self) -> tuple[SemanticCall, ...]:
    return tuple(call for group in self.semantic_call_groups for call in group)
