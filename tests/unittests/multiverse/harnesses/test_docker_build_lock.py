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

"""Contracts for the process-shared Docker build lock."""

from multiverse_cli import runtime

from multiverse.harnesses.common.docker_build_lock import docker_build_lock_path


def test_cli_and_runner_use_the_same_process_shared_lock():
  assert runtime._docker_build_lock_path() == docker_build_lock_path()
