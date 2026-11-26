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

import json
import os
from typing import Any

from multiverse.utils.json_safe import DatetimeAwareJSONEncoder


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
