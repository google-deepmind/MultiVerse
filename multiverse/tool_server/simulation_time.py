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

"""Trusted simulation-time metadata shared by native and harness runtimes."""

from datetime import datetime
import os
import re
from typing import Any

SIMULATION_LOCAL_DATETIME_ENV = "MULTIVERSE_SIMULATION_LOCAL_DATETIME"

_CURRENT_DATETIME_RE = re.compile(
    r"(?m)^[ \t]*/// CURRENT DATETIME ///[ \t]*\r?\n"
    r"[ \t]*([^\r\n]+?)[ \t]*$"
)


def extract_simulation_local_datetime(global_context: Any) -> str | None:
  """Return the explicitly marked ISO datetime from trusted task context."""
  if not isinstance(global_context, str):
    return None
  matches = list(_CURRENT_DATETIME_RE.finditer(global_context))
  if len(matches) != 1:
    return None
  return normalize_simulation_local_datetime(matches[0].group(1))


def normalize_simulation_local_datetime(value: Any) -> str | None:
  """Return one normalized ISO datetime, or ``None`` for invalid input."""
  if not isinstance(value, str):
    return None
  candidate = value.strip()
  try:
    parsed = datetime.fromisoformat(candidate.replace("Z", "+00:00"))
  except ValueError:
    return None
  return parsed.isoformat()


def configure_simulation_local_datetime_value(value: Any) -> str | None:
  """Install an already-extracted trusted datetime in process metadata."""
  normalized = normalize_simulation_local_datetime(value)
  if normalized is None:
    os.environ.pop(SIMULATION_LOCAL_DATETIME_ENV, None)
  else:
    os.environ[SIMULATION_LOCAL_DATETIME_ENV] = normalized
  return normalized


def configure_simulation_local_datetime(global_context: Any) -> str | None:
  """Install one sample's trusted local datetime in process-local metadata."""
  return configure_simulation_local_datetime_value(
      extract_simulation_local_datetime(global_context)
  )
