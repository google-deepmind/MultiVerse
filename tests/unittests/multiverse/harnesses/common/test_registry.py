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

"""Tests for multiverse.harnesses.common.registry."""

import pytest

from multiverse.harnesses.common.registry import get_harness_definition
from multiverse.harnesses.common.registry import HARNESS_NAMES


def test_registry_has_one_stable_entry_per_supported_harness():
  assert HARNESS_NAMES == ("opencode", "openclaw", "openhands", "hermes")
  assert len(set(HARNESS_NAMES)) == len(HARNESS_NAMES)


def test_registry_records_only_real_runtime_differences():
  opencode = get_harness_definition("opencode")
  openclaw = get_harness_definition("openclaw")
  openhands = get_harness_definition("openhands")
  hermes = get_harness_definition("hermes")

  assert opencode.reconciles_native_trace
  assert openhands.reconciles_native_trace
  assert openhands.action_runs_in_evaluator
  assert openclaw.requires_isolated_network
  assert hermes.supports_self_improving

  assert not opencode.action_runs_in_evaluator
  assert not openclaw.reconciles_native_trace
  assert not hermes.requires_isolated_network


@pytest.mark.parametrize("name", ["", "unknown", None])
def test_unknown_harness_is_rejected(name):
  with pytest.raises(ValueError, match="Unknown harness type"):
    get_harness_definition(name)
