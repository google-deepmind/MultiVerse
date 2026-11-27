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
Custom message classes used in place of langchain_core.messages.

These classes provide a simple interface for representing conversation messages
between users and LLMs, including support for tool/function calling.
"""

import json
from typing import Any
from typing import Dict
from typing import List
from typing import Optional
from typing import Union


class BaseMessage:
  """Base class for all message types."""

  def __init__(
      self,
      content: Union[str, List[Dict[str, Any]]] = "",
      type: Optional[str] = None,
      **kwargs,
  ):
    """
    Initialize a base message.

    Args:
        content: The message content (string or list of content blocks)
        type: Message type (optional, mainly for debugging)
        **kwargs: Additional attributes to store on the message
    """
    self.content = content
    self.type = type or self.__class__.__name__

    # Store any additional attributes
    for key, value in kwargs.items():
      setattr(self, key, value)

  def pretty_print(self) -> str:
    """Pretty print the message for debugging."""
    output = f"\n{'=' * 60}\n"
    output += f"Message Type: {self.type}\n"
    output += f"{'-' * 60}\n"

    if isinstance(self.content, str):
      output += f"Content: {self.content}\n"
    elif isinstance(self.content, list):
      output += "Content (structured):\n"
      output += json.dumps(self.content, indent=2)
      output += "\n"

    # Show tool calls if present
    tool_calls = getattr(self, "tool_calls", None)
    if tool_calls:
      output += f"{'-' * 60}\n"
      output += "Tool Calls:\n"
      output += json.dumps(tool_calls, indent=2)
      output += "\n"

    # Show tool call ID if present
    tool_call_id = getattr(self, "tool_call_id", None)
    if tool_call_id:
      output += f"{'-' * 60}\n"
      output += f"Tool Call ID: {tool_call_id}\n"

    output += f"{'=' * 60}\n"
    print(output)
    return output

  def to_dict(self) -> Dict[str, Any]:
    """Convert message to dictionary format (langchain-compatible)."""
    data = {
        "content": self.content,
    }

    # Include any additional attributes in data
    for key, value in self.__dict__.items():
      if key not in ["content", "type"]:
        data[key] = value

    return {
        "type": self.type.lower().replace("message", ""),
        "data": data,
    }

  # Alias for LangChain compatibility
  model_dump = to_dict


class SystemMessage(BaseMessage):
  """System message for setting context/instructions."""

  def __init__(self, content: Union[str, List[Dict[str, Any]]] = "", **kwargs):
    super().__init__(content=content, type="system", **kwargs)


class HumanMessage(BaseMessage):
  """Human/user message."""

  def __init__(self, content: Union[str, List[Dict[str, Any]]] = "", **kwargs):
    super().__init__(content=content, type="human", **kwargs)


class AIMessage(BaseMessage):
  """AI/assistant message with optional tool calls."""

  def __init__(
      self,
      content: Union[str, List[Dict[str, Any]]] = "",
      tool_calls: Optional[List[Dict[str, Any]]] = None,
      **kwargs,
  ):
    """
    Initialize an AI message.

    Args:
        content: The message content
        tool_calls: List of tool/function calls made by the AI
        **kwargs: Additional attributes
    """
    super().__init__(content=content, type="ai", **kwargs)
    self.tool_calls = tool_calls or []


class ToolMessage(BaseMessage):
  """Tool/function execution result message."""

  def __init__(
      self,
      content: Union[str, List[Dict[str, Any]]] = "",
      tool_call_id: Optional[str] = None,
      name: Optional[str] = None,
      status: Optional[str] = None,
      **kwargs,
  ):
    """
    Initialize a tool message.

    Args:
        content: The tool execution result
        tool_call_id: ID of the tool call this responds to
        name: Name of the tool that was called
        status: Execution status (e.g., "success", "error")
        **kwargs: Additional attributes
    """
    super().__init__(content=content, type="tool", **kwargs)
    self.tool_call_id = tool_call_id
    if name:
      self.name = name
    if status:
      self.status = status


def messages_to_dict(messages: List[BaseMessage]) -> List[Dict[str, Any]]:
  """
  Convert a list of message objects to dictionary format.

  Args:
      messages: List of message objects

  Returns:
      List of dictionaries representing the messages
  """
  return [msg.to_dict() for msg in messages]


def messages_from_dict(messages: List[Dict[str, Any]]) -> List[BaseMessage]:
  """
  Convert a list of dictionaries to message objects.

  Handles LangChain's serialization format which wraps data in a "data" key.
  Preserves all fields including custom ones like 'signature' in tool_calls
  (needed for Gemini thought_signature).

  Args:
      messages: List of dictionaries representing messages

  Returns:
      List of message objects with all attributes preserved
  """
  result = []
  for msg_dict in messages:
    msg_type = msg_dict.get("type", "")

    # LangChain wraps message data in a "data" key
    data = msg_dict.get("data", msg_dict)
    content = data.get("content", "")

    # Get extra kwargs from data (everything except type and content)
    kwargs = {k: v for k, v in data.items() if k not in ["type", "content"]}

    if msg_type == "system":
      result.append(SystemMessage(content=content, **kwargs))
    elif msg_type == "human":
      result.append(HumanMessage(content=content, **kwargs))
    elif msg_type == "ai":
      tool_calls = kwargs.pop("tool_calls", [])
      result.append(AIMessage(content=content, tool_calls=tool_calls, **kwargs))
    elif msg_type == "tool":
      tool_call_id = kwargs.pop("tool_call_id", None)
      name = kwargs.pop("name", None)
      status = kwargs.pop("status", None)
      result.append(
          ToolMessage(
              content=content,
              tool_call_id=tool_call_id,
              name=name,
              status=status,
              **kwargs,
          )
      )
    else:
      result.append(BaseMessage(content=content, type=msg_type, **kwargs))

  return result


def is_message_type(msg: Any, msg_type: str) -> bool:
  """Check if a message is of a given type, supporting both custom and
  langchain messages.

  Shared by all client modules.

  Args:
      msg: Message object to check
      msg_type: Type name to check (e.g., "system", "human", "ai", "tool")

  Returns:
      True if the message is of the given type
  """
  if isinstance(msg, (SystemMessage, HumanMessage, AIMessage, ToolMessage)):
    return msg.type.lower() == msg_type.lower()

  # Langchain message: derive the type from the class name.
  class_name = msg.__class__.__name__.lower()
  return (
      msg_type.lower() in class_name
      or class_name.replace("message", "") == msg_type.lower()
  )


def usage_dict(
    input_tokens: int, output_tokens: int, total_tokens: Optional[int] = None
) -> Dict[str, int]:
  """Normalized usage_metadata payload every client attaches to AIMessage.

  Result and cost reporting read `total_tokens` from this dict, so keep the
  shape identical across providers.
  """
  input_tokens = input_tokens or 0
  output_tokens = output_tokens or 0
  return {
      "input_tokens": input_tokens,
      "output_tokens": output_tokens,
      "total_tokens": (
          int(total_tokens)
          if total_tokens is not None
          else input_tokens + output_tokens
      ),
  }
