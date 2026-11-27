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

"""Bounded, non-content diagnostics for harness response envelopes.

These helpers deliberately retain only fixed structural categories.  A model
or provider can influence unknown ``type``/finish strings, so unknown values
are collapsed to ``"other"`` instead of being copied into result artifacts.
No helper in this module reads response text, tool arguments, raw bodies, or
request identifiers.
"""

from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Mapping
from typing import Any

MAX_RESPONSE_DIAGNOSTIC_ITEMS = 64


def safe_member(value: Any, name: str) -> Any:
  """Read one mapping/object field without serializing the source object."""
  try:
    if isinstance(value, Mapping):
      return value.get(name)
    return getattr(value, name, None)
  except Exception:  # Diagnostics must never change harness behavior.
    return None


def bounded_enum(value: Any, allowed: Iterable[str]) -> str | None:
  """Return an allowlisted structural value, collapsing novel strings."""
  allowed_values = frozenset(allowed)
  if value is None:
    return None
  if isinstance(value, str) and value in allowed_values:
    return value
  return "other"


def bounded_item_count(items: Any) -> tuple[int, bool]:
  """Count at most the diagnostic limit and report whether more existed."""
  if items is None:
    return 0, False
  try:
    iterator = iter(items)
  except TypeError:
    return 0, False

  observed = 0
  try:
    for _item in iterator:
      if observed >= MAX_RESPONSE_DIAGNOSTIC_ITEMS:
        return observed, True
      observed += 1
  except Exception:
    # A malformed/lazy diagnostic source is not allowed to affect the call.
    return observed, True
  return observed, False


def bounded_type_counts(
    items: Any, *, allowed_types: tuple[str, ...]
) -> dict[str, Any]:
  """Summarize item ``type`` fields with a fixed, bounded output schema."""
  if "other" in allowed_types or len(set(allowed_types)) != len(allowed_types):
    raise ValueError(
        "allowed_types must be unique and must not contain 'other'"
    )

  counts = {type_name: 0 for type_name in allowed_types}
  counts["other"] = 0
  observed = 0
  truncated = False

  if items is not None:
    try:
      iterator = iter(items)
    except TypeError:
      iterator = iter(())
    try:
      for item in iterator:
        if observed >= MAX_RESPONSE_DIAGNOSTIC_ITEMS:
          truncated = True
          break
        item_type = safe_member(item, "type")
        bucket = (
            item_type
            if (
                isinstance(item_type, str)
                and item_type in counts
                and item_type != "other"
            )
            else "other"
        )
        counts[bucket] += 1
        observed += 1
    except Exception:
      truncated = True

  return {
      "observed": observed,
      "truncated": truncated,
      "types": counts,
  }


__all__ = [
    "MAX_RESPONSE_DIAGNOSTIC_ITEMS",
    "bounded_enum",
    "bounded_item_count",
    "bounded_type_counts",
    "safe_member",
]
