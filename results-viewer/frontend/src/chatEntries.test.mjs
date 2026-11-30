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

import test from 'node:test';
import assert from 'node:assert/strict';
import { chatEntries } from './chatEntries.js';

const system = content => ({ type: 'system', data: { content } });
const human = content => ({ type: 'human', data: { content } });
const ai = content => ({ type: 'ai', data: { content } });
const tool = content => ({ type: 'tool', data: { content } });
const summary = { tool_call_results: [] };
const kinds = logs => chatEntries(logs).map(({ kind }) => kind);

test('the reason a run stopped stays after the last message, apart from the system prompt', () => {
  const logs = [
    system('# SYSTEM: instructions'), human('USER_QUERY: do it'), ai('Looking.'), tool('{}'),
    system('[run aborted] context length exceeded: 263405 input tokens'), summary,
  ];
  const shown = chatEntries(logs);
  assert.deepEqual(shown.map(({ kind }) => kind), ['system_prompt', 'human', 'ai', 'run_aborted']);
  assert.equal(shown.at(-1).text, 'context length exceeded: 263405 input tokens');
  assert.equal(shown[0].entry, logs[0]);
});

test('a run that stops before the model answers still has its reason apart from the system prompt', () => {
  assert.deepEqual(kinds([system('prompt'), human('query'), system('[run aborted] turn deadline exceeded')]),
    ['system_prompt', 'human', 'run_aborted']);
  assert.deepEqual(kinds([system('[run aborted] setup failed')]), ['run_aborted']);
});

test('a system entry counts as the system prompt only before the first model message', () => {
  assert.deepEqual(kinds([human('query'), system('prompt'), ai('answer'), system('later note')]),
    ['human', 'system_prompt', 'ai', 'system_note']);
});

test('a bare query repeated by the full first user message is shown once', () => {
  const logs = [system('prompt'), human('do it'), human('USER_QUERY: do it\nADDITIONAL_CONTEXT:'), ai('done')];
  const shown = chatEntries(logs);
  assert.deepEqual(shown.map(({ kind }) => kind), ['system_prompt', 'human', 'ai']);
  assert.equal(shown[1].entry, logs[2]);
  // Two different user messages are both kept.
  assert.deepEqual(kinds([human('first'), human('second'), ai('done')]), ['human', 'human', 'ai']);
});

test('entries the chat view does not show, and a missing trajectory, give no entries', () => {
  assert.deepEqual(kinds([tool('{}'), summary, null]), []);
  assert.deepEqual(kinds(undefined), []);
});

test('a hint of the annotator is its own kind, in the order it was given', () => {
  const hint = content => ({ type: 'hint', data: { content } });
  assert.deepEqual(kinds([human('USER_QUERY: reply'), ai('Looking.'), hint('Tag the requester.'), ai('Done.')]),
    ['human', 'ai', 'hint', 'ai']);
});
