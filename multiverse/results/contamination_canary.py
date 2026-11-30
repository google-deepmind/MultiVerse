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

"""Contamination canary of a task, as its published result records carry it.

A result record holds the trajectory of one attempt at a task, so it carries
the canary of that task under the same field name. The canary is publication
metadata of the host: the scheduler reads it from the task, and the
publication step adds it to a result after every model call of the task has
finished. No request to an agent, a user simulator, or a verifier contains it.
"""

from __future__ import annotations

from typing import Any

CONTAMINATION_CANARY_FIELD = "contamination_canary"


def task_contamination_canary(task: Any) -> str | None:
  """Return the contamination canary of a task object, if it has one."""
  if not isinstance(task, dict):
    return None
  canary = task.get(CONTAMINATION_CANARY_FIELD)
  return canary if isinstance(canary, str) and canary else None


__all__ = [
    "CONTAMINATION_CANARY_FIELD",
    "task_contamination_canary",
]
