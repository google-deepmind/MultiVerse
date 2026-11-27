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

"""Base class for all agents."""

from abc import ABC
from abc import abstractmethod
from typing import Any
from typing import Dict
from typing import List
from typing import Tuple


class BaseAgent(ABC):
  """Base class for all agents.

  This class defines the interface that all agents must implement, including
  initialization and a step function for executing agent logic.
  """

  @abstractmethod
  def __init__(self, config: Dict[str, Any], tools: List[Any]):
    """Initializes the agent with its specific configuration and available tools.

    Args:
      config: A dictionary containing the agent's configuration.
      tools: A list of tool objects that the agent can use.
    """
    self.config = config
    self.tools = tools

  @abstractmethod
  def step(
      self, messages: List[Any], call_type: str = "default"
  ) -> Tuple[Any, Any]:
    """Executes a single step of the agent.

    Args:
      messages: A list of messages in the conversation.
      call_type: The type of call to make.

    Returns:
      A tuple of the model response and a dictionary of execution context
      information.
    """
    pass
