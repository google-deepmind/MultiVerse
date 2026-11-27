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
Custom LLM wrapper module used in place of langchain.

This module provides a simple, direct interface to various LLM providers
without the overhead of abstraction layers like langchain.
"""

from typing import TYPE_CHECKING

from multiverse.llm.base import BaseLLMClient
from multiverse.llm.messages import AIMessage
from multiverse.llm.messages import BaseMessage
from multiverse.llm.messages import HumanMessage
from multiverse.llm.messages import messages_to_dict
from multiverse.llm.messages import SystemMessage
from multiverse.llm.messages import ToolMessage

if TYPE_CHECKING:
  from multiverse.llm.anthropic_client import AnthropicClient
  from multiverse.llm.gemini_client import GeminiClient
  from multiverse.llm.openai_client import OpenAIClient

_LAZY_CLIENTS = {
    "AnthropicClient": "multiverse.llm.anthropic_client",
    "GeminiClient": "multiverse.llm.gemini_client",
    "OpenAIClient": "multiverse.llm.openai_client",
}


def __getattr__(name: str):
  module_path = _LAZY_CLIENTS.get(name)
  if module_path is not None:
    import importlib

    module = importlib.import_module(module_path)
    value = getattr(module, name)
    globals()[name] = value
    return value
  raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "BaseMessage",
    "SystemMessage",
    "HumanMessage",
    "AIMessage",
    "ToolMessage",
    "messages_to_dict",
    "BaseLLMClient",
    "GeminiClient",
    "AnthropicClient",
    "OpenAIClient",
]
