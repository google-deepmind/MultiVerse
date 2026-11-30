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

from multiverse_cli import runtime as cli_runtime
import pytest

from multiverse.harnesses.common.registry import agent_type
from multiverse.harnesses.common.registry import BARE_HARNESS
from multiverse.harnesses.common.registry import END_USER_HARNESS_NAMES
from multiverse.harnesses.common.registry import get_harness_definition


def test_registry_has_one_stable_entry_per_supported_harness():
  assert END_USER_HARNESS_NAMES == (
      "opencode",
      "openclaw",
      "openhands",
      "hermes",
  )
  assert len(set(END_USER_HARNESS_NAMES)) == len(END_USER_HARNESS_NAMES)


def test_the_command_names_the_harnesses_as_the_evaluation_code_does():
  # The command package does not import the evaluation code, so it states the
  # names of `--harness` itself.
  assert cli_runtime.BARE_HARNESS == BARE_HARNESS == "bare"
  assert cli_runtime.END_USER_HARNESS_NAMES == END_USER_HARNESS_NAMES
  assert BARE_HARNESS not in END_USER_HARNESS_NAMES


def test_the_harness_decides_the_agent_type():
  # The bare harness, which the evaluation code writes as no harness.
  assert agent_type(None) == "bare_harness_agent"
  assert agent_type("") == "bare_harness_agent"
  assert agent_type(BARE_HARNESS) == "bare_harness_agent"
  for harness in END_USER_HARNESS_NAMES:
    assert agent_type(harness) == "end_user_harness_agent"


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
