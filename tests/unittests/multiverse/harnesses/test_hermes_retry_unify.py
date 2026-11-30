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

"""Hermes retry timing must be observable without retaining error prose."""

from importlib.util import module_from_spec
from importlib.util import spec_from_file_location
from pathlib import Path
import sys
import types

_SOURCE = (
    Path(__file__).parents[4]
    / "docker/patches/hermes"
    / "multiverse_hermes_patches"
    / "retry_unify.py"
)


def test_retry_backoff_emits_content_free_phase_timing(monkeypatch, capsys):
  retry_policy = types.ModuleType("retry_policy")
  retry_policy.RETRY_POLICY_CAP = 30.0
  retry_policy.RETRY_POLICY_INITIAL = 1.0
  retry_policy.RETRY_POLICY_JITTER = 1.0
  retry_utils = types.ModuleType("agent.retry_utils")
  retry_utils.jittered_backoff = lambda attempt, **kwargs: 2.5
  conversation_loop = types.ModuleType("agent.conversation_loop")
  conversation_loop.jittered_backoff = retry_utils.jittered_backoff
  agent = types.ModuleType("agent")
  agent.retry_utils = retry_utils
  agent.conversation_loop = conversation_loop
  monkeypatch.setitem(sys.modules, "retry_policy", retry_policy)
  monkeypatch.setitem(sys.modules, "agent", agent)
  monkeypatch.setitem(sys.modules, "agent.retry_utils", retry_utils)
  monkeypatch.setitem(sys.modules, "agent.conversation_loop", conversation_loop)

  spec = spec_from_file_location("_test_hermes_retry_unify", _SOURCE)
  module = module_from_spec(spec)
  spec.loader.exec_module(module)
  assert retry_utils.jittered_backoff(3, error="must-not-be-logged") == 2.5

  stderr = capsys.readouterr().err
  assert "phase=retry_backoff attempt=3 wait_seconds=2.500" in stderr
  assert "must-not-be-logged" not in stderr
