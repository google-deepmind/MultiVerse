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

"""Contracts and policies shared by end-user harness backends."""

from multiverse.harnesses.common.protocol import HarnessTurn
from multiverse.harnesses.common.protocol import NativeActivity
from multiverse.harnesses.common.protocol import SemanticCall
from multiverse.harnesses.common.registry import END_USER_HARNESS_NAMES
from multiverse.harnesses.common.registry import get_harness_definition
from multiverse.harnesses.common.registry import HarnessDefinition

__all__ = [
    "END_USER_HARNESS_NAMES",
    "HarnessDefinition",
    "HarnessTurn",
    "NativeActivity",
    "SemanticCall",
    "get_harness_definition",
]
