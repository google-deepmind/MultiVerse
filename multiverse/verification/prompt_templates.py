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
Prompt Templates Module

Provides classes for creating and managing prompt templates for LLM evaluations.
"""

from abc import ABC
from abc import abstractmethod
import re
from string import Template
from typing import Any


class PromptTemplate(ABC):
  """Abstract base class for prompt templates."""

  @abstractmethod
  def format(self, **kwargs: Any) -> str:
    """Format the prompt template with the given arguments."""
    pass


class SimplePromptTemplate(PromptTemplate):
  """Simple string-based prompt template implementation.

  Supports two placeholder syntaxes:
  - ${variable} - Shell-style syntax (preferred, avoids conflicts with JSON)
  - {variable} - Python format-style syntax (fallback)

  The template automatically detects which syntax is used and applies
  the appropriate substitution method.
  """

  def __init__(self, template: str):
    """
    Initialize the template with a format string.

    Args:
        template: The template string with placeholders like ${query_text} or {query_text}
    """
    self.template = template
    # Detect if template uses ${...} syntax (shell-style)
    self._uses_dollar_syntax = bool(
        re.search(r'\$\{[a-zA-Z_][a-zA-Z0-9_]*\}', template)
    )

  def format(self, **kwargs: Any) -> str:
    """
    Format the template with the given arguments.

    Uses string.Template for ${...} syntax (safe with JSON curly braces),
    or str.format() for {...} syntax.

    Args:
        **kwargs: Arguments to format into the template

    Returns:
        The formatted prompt string
    """
    if self._uses_dollar_syntax:
      # Use string.Template which only substitutes ${var} or $var patterns
      # This is safe for templates containing JSON with curly braces
      return Template(self.template).safe_substitute(**kwargs)
    else:
      # {var} style templates use str.format, which parses braces in the
      # template, not in replacement values. Literal braces in such a
      # template must therefore be escaped in the template itself ({{ and
      # }}); escaping values here would corrupt JSON diffs and literal merge
      # tags such as {{firstName}}.
      return self.template.format(**kwargs)
