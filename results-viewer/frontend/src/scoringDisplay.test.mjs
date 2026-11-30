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

test('a partial score and a verifier error have the same outcome in the task row and inspector', () => {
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
      assert.match(row, /title="DB State: Verifier error/);
      assert.match(detail, /metric-item--rater-error/);
      assert.equal(detail.includes('Click for error details'), metrics.verifier_dblevel_error === 'timed out');
    }
  }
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
