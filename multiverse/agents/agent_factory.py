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

"""Creates the agent selected by the configuration."""

import os
from typing import Any
from typing import Dict
from typing import List

# Gemini is AI Studio-only. Remove the google-genai SDK's ambient Vertex switch
# before importing any agent or provider module.
os.environ.pop("GOOGLE_GENAI_USE_VERTEXAI", None)

from multiverse.agents.bare_harness_agent import BareHarnessAgent
from multiverse.agents.base import BaseAgent
from multiverse.agents.end_user_harness_agent import EndUserHarnessAgent


def create_agent(config: Dict[str, Any], tools: List[Any]) -> BaseAgent:
  """Creates an agent based on the configuration.

  Args:
    config: A dictionary containing the agent's configuration.
    tools: A list of tool objects that the agent can use.

  Returns:
    An instance of the selected agent.
  """

  agent_type = config.get("agent_type")
  if agent_type == "bare_harness_agent":
    return BareHarnessAgent(config, tools)
  elif agent_type == "end_user_harness_agent":
    return EndUserHarnessAgent(config, tools)
  else:
    raise ValueError(f"Unknown agent type: {agent_type}")
