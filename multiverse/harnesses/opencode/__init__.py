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

"""Public OpenCode harness setup API."""

from multiverse.harnesses.opencode.backend import build_opencode_config
from multiverse.harnesses.opencode.backend import DEFAULT_OPENCODE_IMAGE
from multiverse.harnesses.opencode.backend import OPENCODE_IMAGE
from multiverse.harnesses.opencode.backend import setup_opencode_container
from multiverse.harnesses.opencode.backend import start_opencode_backend
from multiverse.harnesses.opencode.trace import read_opencode_native_turns

__all__ = [
    "DEFAULT_OPENCODE_IMAGE",
    "OPENCODE_IMAGE",
    "build_opencode_config",
    "read_opencode_native_turns",
    "setup_opencode_container",
    "start_opencode_backend",
]
