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

"""
Base interface for LLM clients.

This module defines the abstract interface that all LLM provider implementations
must follow, ensuring consistency across different providers.
"""

from abc import ABC
from abc import abstractmethod
from typing import Any
from typing import Dict
from typing import List


class BaseLLMClient(ABC):
  """Abstract base class for LLM clients."""

  # The default is False so that third-party and local implementations need
  # not produce a terminal record. MultiVerse's built-in SDK adapters set it
  # to True because silently losing their structured terminal record would
  # turn provider failures into scores.
  requires_terminal_outcome = False

  @abstractmethod
  def invoke(self, messages: List[Any]) -> Any:
    """
    Invoke the LLM with a list of messages.

    Args:
        messages: List of message objects (SystemMessage, HumanMessage, etc.)

    Returns:
        AI response message with content and optional tool calls
    """
    pass

  @abstractmethod
  def bind_tools(self, tools: List[Dict[str, Any]]) -> "BaseLLMClient":
    """
    Bind tools/functions to the LLM for function calling.

    Args:
        tools: List of tool/function schemas

    Returns:
        Self or a new instance with tools bound
    """
    pass
