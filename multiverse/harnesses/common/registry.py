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

"""Authoritative registry of the harnesses and of the agent that runs each."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class HarnessDefinition:
  """Stable capability differences shared by runner and evaluator code."""

  name: str
  action_runs_in_evaluator: bool = False
  requires_isolated_network: bool = False
  reconciles_native_trace: bool = False
  supports_self_improving: bool = False
  # How the developer instructions reach this harness's own system prompt.
  # "setup_file" is written by the worker before the container starts;
  # "request" rides every chat-completions call; "agent_context" is set on the
  # in-process SDK agent. Both the worker and EndUserHarnessAgent branch on it.
  developer_instruction_channel: str = ""


_HARNESS_DEFINITIONS = (
    HarnessDefinition(
        "opencode",
        reconciles_native_trace=True,
        developer_instruction_channel="setup_file",
    ),
    HarnessDefinition(
        "openclaw",
        requires_isolated_network=True,
        developer_instruction_channel="request",
    ),
    HarnessDefinition(
        "openhands",
        action_runs_in_evaluator=True,
        reconciles_native_trace=True,
        developer_instruction_channel="agent_context",
    ),
    HarnessDefinition(
        "hermes",
        supports_self_improving=True,
        developer_instruction_channel="setup_file",
    ),
)

# The end-user harnesses.
END_USER_HARNESS_NAMES = tuple(
    definition.name for definition in _HARNESS_DEFINITIONS
)
_HARNESS_BY_NAME = {
    definition.name: definition for definition in _HARNESS_DEFINITIONS
}

# The bare harness is a plain loop of model calls and tool calls. It is the
# default of `multiverse eval --harness`. The evaluation code names an end-user
# harness only, so a run under the bare harness has no harness name (None).
BARE_HARNESS = "bare"

# The agent that runs the model, as result files and run metadata record it:
# `BareHarnessAgent` under the bare harness, `EndUserHarnessAgent` under an
# end-user harness.
BARE_HARNESS_AGENT = "bare_harness_agent"
END_USER_HARNESS_AGENT = "end_user_harness_agent"


def agent_type(harness: str | None) -> str:
  """Return the agent type of a run: the harness decides it, nothing else."""
  if not harness or harness == BARE_HARNESS:
    return BARE_HARNESS_AGENT
  return END_USER_HARNESS_AGENT


def get_harness_definition(name: str) -> HarnessDefinition:
  """Return one supported harness definition or reject the name."""
  try:
    return _HARNESS_BY_NAME[name]
  except (KeyError, TypeError):
    raise ValueError(f"Unknown harness type: {name}") from None


__all__ = [
    "BARE_HARNESS",
    "BARE_HARNESS_AGENT",
    "END_USER_HARNESS_AGENT",
    "END_USER_HARNESS_NAMES",
    "HarnessDefinition",
    "agent_type",
    "get_harness_definition",
]
