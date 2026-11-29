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

import { afterEach, expect, it, vi } from 'vitest';
import { api } from '../api';

afterEach(() => vi.unstubAllGlobals());

function fail(body: unknown, statusText = 'Unprocessable Entity') {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
    ok: false, statusText, json: async () => body,
  }));
}

it('displays validation messages without stringifying extra diagnostic fields', async () => {
  fail({ detail: [{ loc: ['query', 'index'], type: 'int_parsing', msg: 'Invalid request value' }], internal: 'private-sentinel' });
  await expect(api.goldTrajectory('sample')).rejects.toThrow('Invalid request value');
});

it('keeps the existing string error message', async () => {
  fail({ detail: "ModuleNotFoundError: No module named 'jsonpath_ng'" });
  await expect(api.envStatus('sample')).rejects.toThrow("No module named 'jsonpath_ng'");
});

it('uses the status text for errors outside the declared envelope', async () => {
  fail({ traceback: 'private-sentinel' }, 'Bad Gateway');
  await expect(api.config()).rejects.toThrow('Bad Gateway');
});

it('handles an empty or malformed validation entry without exposing the body', async () => {
  fail({ detail: [null, { input: 'private-sentinel' }] });
  await expect(api.config()).rejects.toThrow('Unprocessable Entity');
});

it('sends the chosen playground mode for creation and editable state updates', async () => {
  const fetch = vi.fn().mockResolvedValue({ ok: true, json: async () => ({}) });
  vi.stubGlobal('fetch', fetch);
  await api.spawnPlayground('sample', 'final', 'v1.1.0', 'desktop');
  expect(JSON.parse(fetch.mock.calls[0][1].body)).toEqual({
    sample_id: 'sample', variant: 'final', environment: 'v1.1.0', view_mode: 'desktop',
  });
  await api.pushPlayground('viewer', 'sample', 'initial', 'v1.1.0', 'tools');
  expect(JSON.parse(fetch.mock.calls[1][1].body).view_mode).toBe('tools');
});
