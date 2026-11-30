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

"""Atomic JSON persistence shared by inference, scoring, and run metadata."""

import contextlib
import json
import os
import stat
from typing import Any

from multiverse.utils.json_safe import DatetimeAwareJSONEncoder

# The format of a per-task result file. Every file states the version it
# follows under this key, so that a change of the format (a field renamed,
# removed, or given another type or meaning) can be told apart by a reader
# instead of breaking it. Raise the number with every such change; adding a
# field does not need a new version.
RESULT_SCHEMA_VERSION_FIELD = "schema_version"
RESULT_SCHEMA_VERSION = 1


def with_result_schema_version(payload: dict) -> dict:
  """Return the result with the version of its format as the first field."""
  return {
      RESULT_SCHEMA_VERSION_FIELD: RESULT_SCHEMA_VERSION,
      **{
          key: value
          for key, value in payload.items()
          if key != RESULT_SCHEMA_VERSION_FIELD
      },
  }


@contextlib.contextmanager
def open_bound_artifact(path: str):
  """Open an exact regular artifact without following a final symlink."""
  descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
  with os.fdopen(descriptor, "rb") as source:
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
      raise RuntimeError("bound result artifact is not a regular file")
    yield source


def read_result_artifact(path: str) -> tuple[bytes, dict[str, Any]]:
  """Read one exact regular JSON artifact without following a symlink."""
  with open_bound_artifact(path) as source:
    raw = source.read()
  try:
    payload = json.loads(raw.decode("utf-8"))
  except (UnicodeDecodeError, json.JSONDecodeError) as error:
    raise RuntimeError("bound result artifact is not valid JSON") from error
  if not isinstance(payload, dict):
    raise RuntimeError("bound result artifact is not a JSON object")
  return raw, payload


def atomic_write_json(path: str, payload: Any, indent: int = 4) -> None:
  """Replace one JSON file atomically, cleaning a failed temporary write."""
  tmp_path = f"{path}.tmp.{os.getpid()}"
  try:
    with open(tmp_path, "w") as file:
      json.dump(payload, file, indent=indent, cls=DatetimeAwareJSONEncoder)
    os.replace(tmp_path, path)
  except BaseException:
    try:
      os.remove(tmp_path)
    except OSError:
      pass
    raise
