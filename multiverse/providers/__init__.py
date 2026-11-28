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

"""Clients for the model providers, and the factory that selects one.

Each client is a direct interface to one provider's API, used in place of an
abstraction layer such as langchain. `model_factory.ModelFactory` builds the
client for a model from its entry in `multiverse.model_registry`. This package
imports the registry; the registry does not import this package.
"""

from typing import TYPE_CHECKING

from multiverse.providers.base import BaseLLMClient
from multiverse.providers.messages import AIMessage
from multiverse.providers.messages import BaseMessage
from multiverse.providers.messages import HumanMessage
from multiverse.providers.messages import messages_to_dict
from multiverse.providers.messages import SystemMessage
from multiverse.providers.messages import ToolMessage

if TYPE_CHECKING:
  from multiverse.providers.anthropic_client import AnthropicClient
  from multiverse.providers.gemini_client import GeminiClient
  from multiverse.providers.openai_client import OpenAIClient

_LAZY_CLIENTS = {
    "AnthropicClient": "multiverse.providers.anthropic_client",
    "GeminiClient": "multiverse.providers.gemini_client",
    "OpenAIClient": "multiverse.providers.openai_client",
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
