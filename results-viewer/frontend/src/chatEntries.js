// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     https://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

import { extractTextContent } from './utils.js';

// A run that stops on a model failure (context window, malformed tool call,
// turn deadline) records the reason as a last system entry with this mark.
const RUN_ABORTED_MARK = '[run aborted]';

// The entries of a saved trajectory that the chat view shows, in the order
// the run recorded them. Each is { kind, entry }, where kind is one of:
//   system_prompt  a system entry before the first model message
//   human, ai      a user message or a model message
//   hint           a hint of the annotator who guided a gold trajectory
//   run_aborted    the reason the run stopped, with the mark removed in `text`
//   system_note    any other system entry after the conversation began
// The reason a run stopped stays where the run recorded it, after the last
// message, and is never listed with the system prompt.
export function chatEntries(logs) {
  const entries = (Array.isArray(logs) ? logs : []).filter(Boolean);

  // A trajectory may start with the bare query followed by the full first
  // user message that repeats it; only the full message is shown.
  const conversation = entries.filter(entry => entry.type !== 'system');
  let repeated = null;
  if (conversation.length >= 2 && conversation[0].type === 'human' && conversation[1].type === 'human') {
    const first = extractTextContent(conversation[0].data?.content).trim();
    const second = extractTextContent(conversation[1].data?.content).trim();
    if (second.includes(first) || second.includes('USER_QUERY')) repeated = conversation[0];
  }

  const shown = [];
  let modelHasAnswered = false;
  for (const entry of entries) {
    if (entry === repeated) continue;
    if (entry.type === 'system') {
      const text = extractTextContent(entry.data?.content).trim();
      if (text.startsWith(RUN_ABORTED_MARK)) {
        shown.push({ kind: 'run_aborted', entry, text: text.slice(RUN_ABORTED_MARK.length).trim() });
      } else {
        shown.push({ kind: modelHasAnswered ? 'system_note' : 'system_prompt', entry });
      }
    } else if (entry.type === 'human' || entry.type === 'hint') {
      shown.push({ kind: entry.type, entry });
    } else if (entry.type === 'ai') {
      modelHasAnswered = true;
      shown.push({ kind: 'ai', entry });
    }
  }
  return shown;
}
