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
import { CHECKS, summarize, parseMinutes, settingFor } from './summary.js';

const passed = { verifier_dblevel_verdict: true, final_assertion_verdict: true };
const failed = { ...passed, verifier_instruction_verdict: false };
const visible = new Set(['a', 'b']);
const sample = (id, models = { a: {}, b: {} }, flags = {}) => ({ sample_id: id, models, ...flags });

test('all four settings remain distinct and complete-case agreement excludes missing and errored results', () => {
  const samples = [
    sample('st'), sample('if', undefined, { has_instructions: true }),
    sample('mt', undefined, { is_multiturn: true }),
    sample('mtif', undefined, { is_multiturn: true, has_instructions: true }),
    sample('missing', { a: {} }), sample('error', { a: {}, b: { skipped: true } }),
  ];
  const csv = { st: { a: passed, b: passed }, if: { a: failed, b: failed }, mt: { a: passed, b: failed }, mtif: { a: passed, b: passed }, missing: { a: passed }, error: { a: passed } };
  const result = summarize(samples, csv, visible);
  assert.deepEqual(result.settings.map(s => s.tasks), [3, 1, 1, 1]);
  assert.deepEqual(samples.slice(0, 4).map(settingFor), ['ST', 'IF', 'MT', 'MTIF']);
  assert.equal(result.overview.pass, 7);
  assert.equal(result.overview.fail, 3);
  assert.equal(result.overview.evaluated, 10);
  assert.equal(result.overview.errors, 1);
  assert.equal(result.overview.skipped, 1);
  assert.equal(result.overview.missing, 1);
  assert.equal(result.overview.rate, .7);
  assert.equal(result.consistency.eligible, 4);
  assert.equal(result.consistency.excluded, 2);
  assert.deepEqual(result.consistency.allPass.map(s => s.sample_id), ['st', 'mtif']);
  assert.deepEqual(result.consistency.allFail.map(s => s.sample_id), ['if']);
  assert.deepEqual(result.consistency.mixed.map(s => s.sample_id), ['mt']);
});

test('a case the run has not finished counts as a missing result, not as an error', () => {
  const samples = [sample('done'), sample('waiting', { a: {}, b: { not_run: 'evaluation_in_progress', skipped: false } })];
  const result = summarize(samples, { done: { a: passed, b: passed }, waiting: { a: passed } }, visible);
  assert.equal(result.overview.pass, 3);
  assert.equal(result.overview.missing, 1);
  assert.equal(result.overview.errors, 0);
  assert.equal(result.overview.skipped, 0);
  assert.equal(result.overview.evaluated, 3);
});

test('a run on another task set is not missing the task, and agreement needs two runs that include it', () => {
  const meta = { a: { eval_name: 'st' }, b: { eval_name: 'mt' } };
  const samples = [
    { sample_id: 'in-st', runs: ['st'], models: { a: {} } },
    { sample_id: 'in-mt', runs: ['mt'], models: { b: {} } },
    { sample_id: 'in-both', runs: ['st', 'mt'], models: { a: {} } },
  ];
  const result = summarize(samples, { 'in-st': { a: passed }, 'in-mt': { b: passed }, 'in-both': { a: passed } }, visible, meta);
  assert.equal(result.overview.total, 4);
  assert.equal(result.overview.pass, 3);
  assert.equal(result.overview.missing, 1);
  assert.equal(result.consistency.eligible, 0);
  assert.equal(result.consistency.excluded, 3);
});

test('a diagnosed verifier error and an unresolved verdict count separately', () => {
  const samples = [sample('none'), sample('partial'), sample('rater-error'), sample('known-fail'), sample('setup'), sample('setup-and-scored')];
  const raterError = {
    verifier_dblevel_status: 'scored',
    verifier_final_response_status: 'error',
    verifier_instruction_status: 'not_applicable',
  };
  const csv = {
    none: { a: {} },
    partial: { a: { verifier_dblevel_verdict: true } },
    'rater-error': { a: { ...passed, ...raterError } },
    'known-fail': { a: { ...failed, ...raterError, verifier_final_response_error: 'timeout' } },
    setup: { a: { final_assertion_verdict: true, verifier_instruction_status: 'error', setup_errors: 'Environment unavailable' } },
    'setup-and-scored': { a: { ...passed, setup_errors: 'Recorded setup diagnostic' } },
  };
  const result = summarize(samples, csv, new Set(['a']));
  assert.equal(result.overview.unscored, 2);
  assert.equal(result.overview.fail, 0);
  assert.equal(result.overview.errors, 3);
  assert.equal(result.overview.evaluated, 1);
  assert.equal(result.overview.pass, 1);
  const finalResponseCheck = result.checks.find(c => c.key === 'final_response');
  assert.equal(finalResponseCheck.errors, 1);
  assert.equal(finalResponseCheck.unresolved, 1);
  assert.equal(finalResponseCheck.columns[0].errors, 1);
  assert.equal(finalResponseCheck.columns[0].unresolved, 1);
  assert.equal(finalResponseCheck.applicable, 0);
  assert.equal(finalResponseCheck.rate, null);
  assert.equal(result.checks.find(c => c.key === 'dblevel').applicable, 4);
  assert.equal(result.checks.find(c => c.key === 'assertion').applicable, 4);
  assert.equal(result.checks.find(c => c.key === 'instruction').unresolved, 1);
  assert.equal(result.consistency.eligible, 0);
});

test('pending and errored cases contribute known checks but do not change task success', () => {
  const csv = {
    done: { a: passed },
    pendingPass: { a: { final_assertion_verdict: true } },
    pendingFail: { a: { final_assertion_verdict: false } },
    error: { a: { final_assertion_verdict: false, verifier_dblevel_status: 'error' } },
  };
  const result = summarize(Object.keys(csv).map(id => sample(id)), csv, new Set(['a']));
  assert.equal(result.overview.pass, 1);
  assert.equal(result.overview.evaluated, 1);
  assert.equal(result.overview.unscored, 2);
  assert.equal(result.overview.errors, 1);
  assert.equal(result.checks.find(c => c.key === 'assertion').applicable, 4);
  assert.equal(result.checks.find(c => c.key === 'dblevel').unresolved, 1);
  assert.equal(result.checks.find(c => c.key === 'dblevel').errors, 0);
});

test('outcomes, errors, and split votes of a dimension outside the four verifiers have no effect on analytics', () => {
  const samples = [
    sample('pass', { a: { tool_apis: ['mail'] }, b: { tool_apis: ['mail'] } }),
    sample('mixed'),
    sample('unscored'),
  ];
  const baseline = {
    pass: { a: passed, b: passed },
    mixed: { a: failed, b: passed },
    unscored: { a: {}, b: {} },
  };
  const withExtraDimension = Object.fromEntries(Object.entries(baseline).map(([id, columns]) => [
    id,
    Object.fromEntries(Object.entries(columns).map(([key, metrics]) => [key, {
      ...metrics,
      verifier_extra_verdict: false,
      verifier_extra_error: 'Extra dimension failed',
      verifier_extra_output_text: 'A verdict of the extra dimension',
      verifier_votes: [
        { voter_id: 1, extra: { verdict: true } },
        { voter_id: 2, extra: { verdict: false } },
        { voter_id: 3, extra: { verdict: true } },
      ],
    }])),
  ]));
  const before = summarize(samples, baseline, visible);
  const after = summarize(samples, withExtraDimension, visible);
  assert.deepEqual(after, before);
  assert.deepEqual(CHECKS.map(check => check.key), ['assertion', 'dblevel', 'final_response', 'instruction']);
  assert.deepEqual(CHECKS.map(check => check.label), ['Assertion', 'DB State', 'Response', 'Instruction']);
  assert.equal(after.overview.pass, 3);
  assert.equal(after.overview.fail, 1);
  assert.equal(after.overview.evaluated, 4);
  assert.equal(after.overview.unscored, 2);
  assert.equal(after.consistency.eligible, 2);
  assert.equal(after.consistency.allPass.length, 1);
  assert.equal(after.consistency.mixed.length, 1);
  assert.equal(after.checks.length, 4);
});

test('execution reports observed coverage, preserves zero counts, and uses documented duration units', () => {
  const samples = [
    sample('one', { a: { number_of_tool_calls: 0, number_of_model_calls: 4, number_of_turns: 1, time_taken: '01:30 minutes' } }),
    sample('two', { a: { number_of_tool_calls: '10', number_of_model_calls: 8, number_of_turns: 3, time_taken: 120 } }),
    sample('three', { a: { number_of_tool_calls: null, time_taken_minutes: 2.5 } }),
  ];
  const result = summarize(samples, {}, new Set(['a']));
  assert.deepEqual(result.execution.toolCalls, { median: 5, mean: 5, min: 0, max: 10, observed: 2, total: 3 });
  assert.deepEqual(result.execution.minutes, { median: 2, mean: 2, min: 1.5, max: 2.5, observed: 2, total: 3 });
  assert.equal(parseMinutes('125:59 minutes'), 125 + 59 / 60);
  assert.equal(parseMinutes('120 seconds'), 2);
  assert.equal(parseMinutes('2.5 min'), 2.5);
  assert.equal(parseMinutes('01:99 minutes'), null);
  assert.equal(parseMinutes(120), null);
  assert.equal(parseMinutes('120'), null);
});

test('service exposure counts task-results once and uses whole-task scored success, not tool-call success', () => {
  const samples = [sample('one', { a: { tool_apis: ['mail', 'mail'] }, b: { tool_apis: ['mail', 'calendar'] } }), sample('two', { a: { tool_apis: ['mail'] }, b: { tool_apis: ['calendar'], skipped: true } })];
  const csv = { one: { a: passed, b: failed }, two: { a: passed } };
  const result = summarize(samples, csv, visible);
  const mail = result.services.find(s => s.name === 'mail');
  assert.equal(mail.tasks, 2);
  assert.equal(mail.total, 3);
  assert.equal(mail.evaluated, 3);
  assert.equal(mail.rate, 2 / 3);
  const calendar = result.services.find(s => s.name === 'calendar');
  assert.equal(calendar.evaluated, 1);
  assert.equal(calendar.errors, 1);
  assert.equal(calendar.rate, 0);
});

test('scope and visible-column selection change every denominator without mutating source data', () => {
  const samples = [sample('one'), sample('two')];
  const csv = { one: { a: passed, b: failed }, two: { a: failed, b: passed } };
  const before = JSON.stringify({ samples, csv });
  const result = summarize(samples.slice(0, 1), csv, new Set(['b']), { b: { model_name: 'Model B', eval_name: 'Run 2' } });
  assert.equal(result.overview.tasks, 1);
  assert.equal(result.overview.total, 1);
  assert.equal(result.overview.rate, 0);
  assert.equal(result.columns[0].label, 'Model B');
  assert.equal(result.columns[0].evalName, 'Run 2');
  assert.equal(JSON.stringify({ samples, csv }), before);
  assert.equal(summarize([], {}, new Set()).overview.rate, null);
});
