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

"""Formats the logs of a task execution."""

from typing import Any
from typing import Dict
from typing import List
from typing import Union

from multiverse.verification.execution_trace import projected_native_call_ids


def _only_projected_activity(entry, projected_activity_ids: set[str]) -> bool:
  data = entry.get('data', {})
  content = data.get('content') if isinstance(data, dict) else None
  return (
      not data.get('tool_calls')
      and isinstance(content, list)
      and bool(content)
      and all(
          isinstance(block, dict)
          and block.get('type') == 'native_activity'
          and block.get('native_call_id') in projected_activity_ids
          for block in content
      )
  )


class LogFormatter:

  def format_logs(
      self,
      logs: List[Dict[str, Any]],
      model_name: str,
      *,
      provider: str | None = None,
      is_harness: bool = False,
  ) -> Dict[str, Any]:
    """Format logs into a structured format.

    Two real shapes exist:
      - Anthropic-native: AI message `content` is a list that interleaves
        `text`, `thinking`, and `tool_use` blocks (the latter carries the
        function call). Handled by `log_claude`.
      - LangChain-shape: AI message `content` is a string or a list of
        `text`/`thinking` blocks, and tool calls live on the separate
        `tool_calls` attribute. This is what HarnessAgent emits, what
        Gemini/OpenAI/OpenRouter/LiteLLM produce, and what every
        non-Anthropic SDK uses. Handled by `log_openai`.

    Routing (in order):
      1. `is_harness=True` → `log_openai`.
      2. Explicit `provider`: anthropic → `log_claude`; else → `log_openai`.
      3. Without a provider, by model-name prefix: claude/sonnet/opus/haiku
         → `log_claude`; everything else → `log_openai`.
    """
    if is_harness:
      return self.log_openai(logs)

    if provider:
      if provider.lower() == 'anthropic':
        return self.log_claude(logs)
      return self.log_openai(logs)

    # No provider given: route by model name prefix.
    name = model_name.lower()
    if '/' in name:
      name = name.split('/', 1)[1]
    if (
        name.startswith('claude')
        or name.startswith('sonnet')
        or name.startswith('opus')
        or name.startswith('haiku')
    ):
      return self.log_claude(logs)
    return self.log_openai(logs)

  @staticmethod
  def format_call_args(raw_args) -> str:
    """Render tool-call arguments defensively.

    Models can emit non-dict arguments. Render those values verbatim so a
    malformed model action remains visible to the raters instead of causing
    an infrastructure failure while saving the result.
    """
    if isinstance(raw_args, dict):
      return ', '.join(f'{key}={val!r}' for key, val in raw_args.items())
    return repr(raw_args)

  def append_line(self, base_str: str, line: str) -> str:
    return base_str + '\n' + line

  def log_openai(
      self, entries: List[Dict[str, Any]]
  ) -> Dict[str, Union[str, int]]:
    """Format LangChain-shape messages: string-or-list content + `tool_calls`
    attribute on AI messages. Filters thinking blocks from formatted output.

    Right formatter for everything except Anthropic's native `tool_use`-
    blocks-in-content shape: HarnessAgent (any model), Gemini, OpenAI/o-series,
    OpenRouter, LiteLLM-routed Qwen/DeepSeek/etc.
    """
    s_base = ''
    fn_count = 0
    projected_activity_ids = projected_native_call_ids(entries)

    for entry in entries:
      if 'type' not in entry:
        continue
      if entry['type'] == 'ai' and _only_projected_activity(
          entry, projected_activity_ids
      ):
        continue

      s_base = self.append_line(s_base, '###')
      s_base = self.append_line(s_base, f"Entry type: {entry['type']}")

      if entry['type'] in ['human', 'system']:
        content = entry.get('data', {}).get('content', '')
        s_base = self.append_line(s_base, content)
      elif entry['type'] == 'ai':
        content = entry.get('data', {}).get('content', '')
        seen_call_ids = set()
        if isinstance(content, str):
          if content:
            s_base = self.append_line(s_base, 'String content:')
            s_base = self.append_line(s_base, content)
        else:
          for subentry in content:
            if isinstance(subentry, str):
              s_base = self.append_line(s_base, 'String content:')
              s_base = self.append_line(s_base, subentry)
            elif subentry.get('type') == 'text':
              s_base = self.append_line(s_base, 'String content:')
              s_base = self.append_line(s_base, subentry.get('text', ''))
            elif subentry.get('type') == 'thinking':
              # Thinking preserved in saved logs but excluded from formatted
              # output fed to verifiers.
              pass
            elif subentry.get('type') == 'tool_use':
              call_id = subentry.get('id')
              if call_id is not None and call_id in seen_call_ids:
                continue
              s_base = self.append_line(s_base, 'Function call:')
              fn_count += 1
              args = self.format_call_args(subentry.get('input', {}))
              s_base = self.append_line(
                  s_base, f"{subentry.get('name', '')}({args})"
              )
              if call_id is not None:
                seen_call_ids.add(call_id)
            elif subentry.get('type') == 'native_activity':
              if subentry.get('native_call_id') in projected_activity_ids:
                continue
              s_base = self.append_line(
                  s_base, 'Native activity (not counted as function call):'
              )
              args = self.format_call_args(subentry.get('arguments'))
              s_base = self.append_line(
                  s_base, f"{subentry.get('tool_name', '')}({args})"
              )
              s_base = self.append_line(s_base, 'Native result:')
              s_base = self.append_line(s_base, str(subentry.get('result', '')))

        for func in entry.get('data', {}).get('tool_calls', []):
          call_id = func.get('id')
          if call_id is not None and call_id in seen_call_ids:
            continue
          s_base = self.append_line(s_base, 'Function call:')
          fn_count += 1
          args = self.format_call_args(func.get('args'))
          s_base = self.append_line(s_base, f"{func['name']}({args})")
          if call_id is not None:
            seen_call_ids.add(call_id)
      elif entry['type'] == 'tool':
        s_base = self.append_line(s_base, 'Response:')
        s_base = self.append_line(s_base, entry['data']['content'])

      s_base = self.append_line(s_base, '###\n\n')

    return {'logs': s_base, 'fnCount': fn_count}

  def log_claude(self, entries: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Format Anthropic-native messages where `content` is a list that
    interleaves `text` / `thinking` / `tool_use` blocks. Also accepts
    LangChain-shape `tool_calls` attribute as a fallback (e.g. HarnessAgent
    running a Claude model would still go through this path).

    Visual output is aligned with log_openai: `Response:` (with colon) and
    `{key}={val!r}` arg rendering — `tool_use.input` is rendered identically
    to LangChain-shape `tool_calls.args`.
    """
    s_base = ''
    fn_count = 0
    projected_activity_ids = projected_native_call_ids(entries)

    for entry in entries:
      if 'type' not in entry:
        continue
      if entry['type'] == 'ai' and _only_projected_activity(
          entry, projected_activity_ids
      ):
        continue

      s_base = self.append_line(s_base, '###')
      s_base = self.append_line(s_base, f"Entry type: {entry['type']}")

      if entry['type'] in ['human', 'system']:
        content = entry.get('data', {}).get('content', '')
        s_base = self.append_line(s_base, content)
        s_base = self.append_line(s_base, '###\n\n')
        continue

      if entry['type'] == 'ai':
        content = entry.get('data', {}).get('content', '')
        seen_tool_call_ids = set()

        if isinstance(content, str):
          # Skip empty strings — matches log_openai to avoid emitting noisy
          # "String content:\n\n" for tool-call-only AI messages.
          if content:
            s_base = self.append_line(s_base, 'String content:')
            s_base = self.append_line(s_base, content)
        else:
          # content is an array; first sub-element being a plain string
          # means we got a "stringified list" — render as-is for visibility.
          if content and isinstance(content[0], str):
            s_base = self.append_line(s_base, str(content))
          else:
            for subentry in content:
              if subentry.get('type') == 'text':
                s_base = self.append_line(s_base, 'String content:')
                s_base = self.append_line(s_base, subentry.get('text', ''))
              elif subentry.get('type') == 'thinking':
                # Thinking content is preserved in saved logs but excluded
                # from formatted output fed to verifiers.
                pass
              elif subentry.get('type') == 'native_activity':
                if subentry.get('native_call_id') in projected_activity_ids:
                  continue
                s_base = self.append_line(
                    s_base,
                    'Native activity (not counted as function call):',
                )
                args = self.format_call_args(subentry.get('arguments'))
                s_base = self.append_line(
                    s_base, f"{subentry.get('tool_name', '')}({args})"
                )
                s_base = self.append_line(s_base, 'Native result:')
                s_base = self.append_line(
                    s_base, str(subentry.get('result', ''))
                )
              elif subentry.get('type') == 'tool_use':
                call_id = subentry.get('id')
                if call_id is None or call_id not in seen_tool_call_ids:
                  s_base = self.append_line(s_base, 'Function call:')
                  fn_count += 1
                  args = self.format_call_args(subentry.get('input', {}))
                  s_base = self.append_line(
                      s_base, f"{subentry.get('name', '')}({args})"
                  )
                  if call_id is not None:
                    seen_tool_call_ids.add(call_id)

        # Also handle LangChain-shape tool calls (separate `tool_calls`
        # attribute). Required for HarnessAgent runs against a Claude model
        # and for any other client that produces langchain-shape AIMessages
        # while still being routed here.
        for func in entry.get('data', {}).get('tool_calls', []):
          call_id = func.get('id')
          if call_id is not None and call_id in seen_tool_call_ids:
            continue
          s_base = self.append_line(s_base, 'Function call:')
          fn_count += 1
          args = self.format_call_args(func.get('args'))
          s_base = self.append_line(s_base, f"{func['name']}({args})")
          if call_id is not None:
            seen_tool_call_ids.add(call_id)

        s_base = self.append_line(s_base, '###\n\n')
        continue

      if entry['type'] == 'tool':
        content = entry.get('data', {}).get('content', '')
        s_base = self.append_line(s_base, 'Response:')
        s_base = self.append_line(s_base, content)
        s_base = self.append_line(s_base, '###\n\n')

    return {'logs': s_base, 'fnCount': fn_count}
