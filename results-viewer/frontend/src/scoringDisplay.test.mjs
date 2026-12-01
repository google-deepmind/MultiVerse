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

import assert from 'node:assert/strict';
import { after, test } from 'node:test';
import { fileURLToPath } from 'node:url';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { createServer } from 'vite';

// Load the same JSX modules as the browser, without starting a web server.
const vite = await createServer({
  root: fileURLToPath(new URL('../', import.meta.url)),
  configFile: false,
  optimizeDeps: { noDiscovery: true },
  server: { middlewareMode: true, hmr: false, watch: null },
});
after(() => vite.close());
const { default: SampleRow } = await vite.ssrLoadModule('/src/components/SampleRow.jsx');
const { default: SampleDetail } = await vite.ssrLoadModule('/src/components/SampleDetail.jsx');
const { default: StatsBar } = await vite.ssrLoadModule('/src/components/StatsBar.jsx');
const render = (component, props) => renderToStaticMarkup(createElement(component, props));
const visibleModels = new Set(['model']);
const modelsMeta = { model: { eval_name: 'run' } };
const sample = (sample_id, model = {}) => ({ sample_id, models: { model }, runs: ['run'] });
const assertionPassed = { final_assertion_verdict: true };
const passed = { ...assertionPassed, verifier_dblevel_verdict: true };

test('a pending or errored score has consistent row and detail labels', () => {
  const task = sample('case');
  for (const [rowLabel, metrics] of [
    ['Unscored', assertionPassed],
    ['Error', { ...assertionPassed, verifier_dblevel_status: 'error' }],
    ['Error', { ...assertionPassed, verifier_dblevel_error: 'timed out' }],
  ]) {
    const props = { sample: task, visibleModels, modelsMeta, csvData: { case: { model: metrics } } };
    const row = render(SampleRow, props);
    const detail = render(SampleDetail, props);
    assert.match(row, new RegExp(`>${rowLabel}</span>`));
    assert.match(detail, new RegExp(`>${rowLabel.toUpperCase()}</div>`));
    assert.match(detail, new RegExp(`class="model-column model-column-${rowLabel.toLowerCase()}"`));
    assert.match(detail, /model-metrics-display/);
    if (rowLabel === 'Error') {
      const expected = metrics.verifier_dblevel_error ? 'Verifier error' : 'Unresolved after scoring error';
      assert.match(row, new RegExp(`title="DB State: ${expected}`));
      assert.match(detail, new RegExp(`<button[^>]*title="${expected}. Click for details"[^>]*><span>DB State</span>`));
    }
  }
});

test('one interrupted vote leaves several checks unresolved without implicating individual verifiers', () => {
  const task = sample('case');
  const metrics = {
    final_assertion_verdict: true,
    verifier_dblevel_status: 'error',
    verifier_final_response_status: 'error',
    verifier_instruction_status: 'not_applicable',
    verifier_dblevel_error: 'timeout',
    setup_errors: 'Setup diagnostic from the harness',
  };
  const props = { sample: task, visibleModels, modelsMeta, csvData: { case: { model: metrics } } };
  const row = render(SampleRow, props);
  assert.match(row, /title="Assertion: Pass"/);
  assert.match(row, /title="DB State: Verifier error: timeout"/);
  assert.match(row, /title="Response: Unresolved after scoring error"/);
  assert.match(row, /title="Instruction: N\/A"/);
  const detail = render(SampleDetail, props);
  assert.match(detail, /aria-label="Verifier error"/);
  assert.match(detail, /title="Unresolved after scoring error"><span>Response<\/span>/);
});

test('a completed score keeps its check verdicts and its setup diagnostic', () => {
  const task = sample('case');
  const metrics = { ...passed, setup_errors: 'Recorded setup diagnostic' };
  const props = { sample: task, visibleModels, modelsMeta, csvData: { case: { model: metrics } } };
  const row = render(SampleRow, props);
  const detail = render(SampleDetail, props);
  assert.match(row, /title="DB State: Pass"/);
  assert.match(row, />Passed<\/span>/);
  assert.match(detail, />PASS<\/div>/);
  assert.match(detail, /model-metrics-display/);
  assert.match(detail, /Recorded setup diagnostic/);
});

test('the run card reports exclusions and counts per-verifier passes among scored cases', () => {
  const allData = [
    sample('pass'), sample('fail'), sample('partial'), sample('rater'), sample('skipped', { skipped: true }),
    sample('waiting', { not_run: 'evaluation_in_progress' }), { sample_id: 'missing', models: {}, runs: ['run'] },
    { sample_id: 'other', models: {}, runs: ['second run'] },
  ];
  const csvData = {
    pass: { model: passed }, fail: { model: { ...passed, verifier_dblevel_verdict: false } },
    partial: { model: assertionPassed }, rater: { model: { ...assertionPassed, verifier_dblevel_status: 'error' } },
  };
  const card = render(StatsBar, { allData, visibleModels, modelsMeta, csvData });
  for (const expected of ['1 / 2 passed', 'Errors: 2/7', 'Unscored: 1/7', 'Not finished: 1/7', 'Missing: 1/7']) {
    assert.ok(card.includes(expected), expected);
  }
  assert.match(card, /Assertion <b>2<\/b>/);
  assert.match(card, /DB State <b>1<\/b>/);
});
