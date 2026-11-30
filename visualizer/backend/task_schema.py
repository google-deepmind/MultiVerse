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

"""Share task normalization with the benchmark in standalone visualizer runs."""

from pathlib import Path
import sys

# Workers run by filename and uvicorn can start from visualizer/. In either
# case, expose the repository package before the vendored backend/multiverse.
_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) in sys.path:
  sys.path.remove(str(_REPO_ROOT))
sys.path.insert(0, str(_REPO_ROOT))

from multiverse.schema.task_schema import gold_tool_call_count  # noqa: E402
from multiverse.schema.task_schema import normalize_task  # noqa: E402

__all__ = ['gold_tool_call_count', 'normalize_task']
