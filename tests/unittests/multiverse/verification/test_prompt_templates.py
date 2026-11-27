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

"""Tests for multiverse.verification.prompt_templates."""

from multiverse.verification.prompt_templates import SimplePromptTemplate


def test_brace_format_preserves_json_replacement_value():
  diff = '[{"path": ["messages", "42"], "d2_content": {"status": "sent"}}]'

  rendered = SimplePromptTemplate('Database difference:\n{model_diff}').format(
      model_diff=diff
  )

  assert rendered == f'Database difference:\n{diff}'


def test_brace_format_preserves_literal_merge_tag_in_value():
  rubric = 'The body must contain {{firstName}} exactly.'

  rendered = SimplePromptTemplate('Rubric: {rubric}').format(rubric=rubric)

  assert rendered == 'Rubric: The body must contain {{firstName}} exactly.'
  assert '{{{{firstName}}}}' not in rendered


def test_brace_template_literal_braces_are_escaped_in_template():
  template = SimplePromptTemplate(
      'Example: {{"status": "sent"}}\nDatabase difference:\n{model_diff}'
  )

  rendered = template.format(model_diff='{"status": "draft"}')

  assert rendered == (
      'Example: {"status": "sent"}\nDatabase difference:\n{"status": "draft"}'
  )


def test_dollar_syntax_still_preserves_braces():
  rendered = SimplePromptTemplate('Difference: ${model_diff}').format(
      model_diff='{"status": "{{firstName}}"}'
  )

  assert rendered == 'Difference: {"status": "{{firstName}}"}'
