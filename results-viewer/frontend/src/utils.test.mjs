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
import { VERIFIERS, VERIFIER_METRIC_MAP, TERMINATION_BADGE, getTerminationDetails, getTerminationReason, getNotRunState } from './constants.js';
import { getSampleModelStatus, getVerifierIssue, getVoteTally, hasSplitVotes, runCoversTask, columnsOfTask, getCellOutcome, countOutcomes } from './utils.js';

const sample = { sample_id: 'task', models: { run: {} } };
const passed = { final_assertion_verdict: true, verifier_dblevel_verdict: true };
const status = metrics => getSampleModelStatus(sample, 'run', { task: { run: metrics } });
// `extra` is not one of the four verifiers.
const withExtraDimension = {
  ...passed,
  verifier_extra_verdict: false,
  verifier_extra_error: 'Extra dimension error',
  verifier_votes: [true, false, true].map((verdict, index) => ({ voter_id: index + 1, extra: { verdict } })),
};

test('viewer exposes exactly the requested four verifier names in order', () => {
  assert.deepEqual(VERIFIERS.map(v => v.label), ['Assertion', 'DB State', 'Response', 'Instruction']);
  assert.deepEqual(Object.keys(VERIFIER_METRIC_MAP), ['assertion', 'dblevel', 'final_response', 'instruction']);
});

test('failures and errors of a dimension outside the four verifiers cannot overturn verifier passes', () => {
  assert.equal(status(withExtraDimension), 'pass');
  for (const verifier of VERIFIERS) {
    assert.equal(status({ ...withExtraDimension, [verifier.metric]: false }), 'fail', verifier.label);
  }
});

const completed = {
  ...passed,
  verifier_dblevel_status: 'scored',
  verifier_final_response_status: 'not_applicable',
  verifier_instruction_status: 'not_applicable',
};

test('a partial result cannot establish overall failure or success', () => {
  for (const verdict of [true, false]) {
    assert.equal(status({ final_assertion_verdict: verdict }), 'unscored');
    assert.equal(status({ verifier_dblevel_verdict: verdict }), 'unscored');
  }
  assert.equal(status({ final_assertion_verdict: true, verifier_final_response_verdict: false }), 'unscored');
  assert.equal(status({ final_assertion_verdict: false, verifier_dblevel_error: 'timeout' }), 'error');
  assert.equal(status(passed), 'pass');
});

test('explicit verifier statuses require every rater to be resolved', () => {
  assert.equal(status(completed), 'pass');
  assert.equal(status({ ...completed, verifier_instruction_status: 'SCORED', verifier_instruction_verdict: false }), 'fail');
  assert.equal(status({ ...completed, final_assertion_verdict: false, verifier_instruction_status: 'error' }), 'error');
  for (const incomplete of [null, 'pending', 'scored']) {
    assert.equal(status({ ...completed, final_assertion_verdict: false, verifier_instruction_status: incomplete }), 'unscored');
  }
  assert.equal(status({ ...completed, verifier_dblevel_status: 'not_applicable', verifier_dblevel_verdict: null }), 'fail');
});

test('legacy error diagnostics retain the evaluator denominator and ignore empty placeholders', () => {
  assert.equal(status({ ...passed, verifier_instruction_error: 'timed out' }), 'pass');
  for (const empty of ['', ' ', 'None', ' None ', false, null]) {
    assert.equal(status({ final_assertion_verdict: false, verifier_dblevel_error: empty }), 'unscored');
    assert.equal(status({ ...passed, setup_errors: empty }), 'pass');
  }
  assert.equal(status({ ...completed, verifier_instruction_error: 'old error' }), 'pass');
  assert.equal(status({ ...completed, verifier_instruction_status: 'pending', verifier_instruction_error: 'old error' }), 'unscored');
});

test('a setup diagnostic leaves a completed verdict intact and identifies an incomplete attempt', () => {
  const diagnostic = { setup_errors: 'Environment reported a setup error' };
  for (const metrics of [passed, completed]) {
    assert.equal(status({ ...metrics, ...diagnostic }), 'pass');
    assert.equal(status({ ...metrics, ...diagnostic, final_assertion_verdict: false }), 'fail');
    assert.equal(status({ ...metrics, ...diagnostic, skipped: true }), 'skipped');
  }
  assert.equal(status({ final_assertion_verdict: false, ...diagnostic }), 'error');
});

test('dimension status records unresolved checks and diagnostics identify a particular verifier', () => {
  const response = VERIFIERS.find(v => v.key === 'final_response');
  assert.equal(getVerifierIssue({ verifier_final_response_status: 'error' }, response), 'unresolved');
  assert.equal(getVerifierIssue({ verifier_final_response_error: 'timed out' }, response), 'error');
  assert.equal(getVerifierIssue({ verifier_final_response_status: 'error', verifier_final_response_error: 'timed out' }, response), 'error');
  assert.equal(getVerifierIssue({ verifier_final_response_status: 'scored', verifier_final_response_error: 'old timeout' }, response), null);
  assert.equal(getVerifierIssue({}, response), null);
});

test('only LLM verifier disagreements count as split votes', () => {
  assert.equal(hasSplitVotes(withExtraDimension), false);
  assert.equal(getVoteTally(withExtraDimension, 'extra'), null);
  const verifierVotes = {
    ...withExtraDimension,
    verifier_votes: withExtraDimension.verifier_votes.map(vote => ({ ...vote, dblevel: vote.extra })),
  };
  assert.equal(hasSplitVotes(verifierVotes), true);
  assert.deepEqual(getVoteTally(verifierVotes, 'dblevel'), { agree: 2, total: 3, split: true });
});

test('termination category comes from the server, then the recorded reason, then the skip state', () => {
  assert.equal(getTerminationReason({ termination_category: 'policy_block', termination_reason: 'policy_block' }, {}), 'policy_block');
  assert.equal(getTerminationReason({ skipped: true }, { termination_category: 'untyped_skip' }), 'untyped_skip');
  assert.equal(getTerminationReason({ termination_reason: 'completed' }, {}), 'completed');
  assert.equal(getTerminationReason({ termination_reason: 'wall_clock_limit' }, {}), 'unknown');
  assert.equal(getTerminationReason({ skipped: true }, undefined), 'untyped_skip');
  assert.equal(getTerminationReason({ skip_reason: 'diagnostic prose' }, {}), null);
});

test('every server termination category has a badge and the details keep the recorded reason', () => {
  // The categories that results/viewer.py assigns.
  assert.deepEqual(Object.keys(TERMINATION_BADGE).sort(), [
    'completed', 'content_filter', 'context_window', 'json_decode', 'malformed', 'model_call_budget',
    'output_limit', 'policy_block', 'security_failure', 'setup_infra', 'transient_infra', 'unknown',
    'unresolved', 'untyped_skip',
  ]);
  const details = getTerminationDetails({ termination_category: 'unknown', termination_reason: 'wall_clock_limit', termination_source: 'result_json:termination_reason' }, {});
  assert.equal(details.category, 'unknown');
  assert.equal(details.original, 'wall_clock_limit');
  assert.match(details.title, /Recorded reason: wall_clock_limit/);
  assert.equal(getTerminationDetails({}, {}), null);
});

test('a case the run has not finished is neither a verdict nor an error', () => {
  const waiting = { sample_id: 'task', models: { run: { not_run: 'evaluation_in_progress', skipped: false } } };
  assert.equal(getSampleModelStatus(waiting, 'run', {}), 'not_run');
  assert.equal(getTerminationReason(waiting.models.run, {}), null);
  // One name for the state; the description says why.
  assert.equal(getNotRunState(waiting.models.run).label, 'Not finished');
  assert.equal(getNotRunState(waiting.models.run).interrupted, false);
  for (const reason of ['evaluation_interrupted', 'evaluation_interrupted_cleanup_failed']) {
    assert.equal(getNotRunState({ not_run: reason }).label, 'Not finished');
    assert.equal(getNotRunState({ not_run: reason }).interrupted, true);
    assert.match(getNotRunState({ not_run: reason }).description, /interrupted/);
  }
  assert.equal(getNotRunState({ skipped: true }), null);
  assert.equal(getNotRunState(undefined), null);
});

test('every result of the listed samples is counted under one outcome', () => {
  const meta = { a: { eval_name: 'st' }, b: { eval_name: 'mt' } };
  const visible = new Set(['a', 'b']);
  const samples = [
    { sample_id: 'passed', runs: ['st'], models: { a: {} } },
    { sample_id: 'failed', runs: ['st'], models: { a: {} } },
    { sample_id: 'errored', runs: ['st'], models: { a: { skipped: true } } },
    { sample_id: 'setup', runs: ['st'], models: { a: {} } },
    { sample_id: 'rater', runs: ['st'], models: { a: {} } },
    { sample_id: 'unscored', runs: ['st'], models: { a: {} } },
    { sample_id: 'waiting', runs: ['mt'], models: { b: { not_run: 'evaluation_in_progress' } } },
    { sample_id: 'lost', runs: ['st', 'mt'], models: { a: {} } },
  ];
  const csv = {
    passed: { a: passed },
    failed: { a: { ...passed, verifier_dblevel_verdict: false } },
    setup: { a: { final_assertion_verdict: true, setup_errors: 'Environment unavailable' } },
    rater: { a: { verifier_dblevel_error: 'timeout' } },
    lost: { a: passed },
  };
  // As written at inference, before scoring: an assertion verdict and nothing else.
  const scoring = { sample_id: 'scoring', runs: ['st'], models: { a: {} } };
  const raterAfterInference = { sample_id: 'raterAfterInference', runs: ['st'], models: { a: {} } };
  const atInference = {
    scoring: { a: { final_assertion_verdict: true } },
    raterAfterInference: { a: { final_assertion_verdict: true, verifier_dblevel_error: 'timeout' } },
  };
  assert.equal(getCellOutcome(scoring, 'a', atInference), 'unscored');
  assert.equal(getCellOutcome(raterAfterInference, 'a', atInference), 'error');
  assert.equal(getCellOutcome(samples[0], 'a', csv), 'pass');
  assert.equal(getCellOutcome(samples[6], 'b', csv), 'not_finished');
  assert.deepEqual(countOutcomes(samples, visible, meta, csv),
    { pass: 2, fail: 1, error: 3, unscored: 1, not_finished: 1, missing: 1 });
  // Only the visible columns are counted.
  assert.deepEqual(countOutcomes(samples, new Set(['b']), meta, csv),
    { pass: 0, fail: 0, error: 0, unscored: 0, not_finished: 1, missing: 1 });
});

test('a column owes a result only for the tasks of its run', () => {
  const meta = { 'm · st': { eval_name: 'st' }, 'm · mt': { eval_name: 'mt' }, 'n · st': { eval_name: 'st' } };
  const visible = new Set(Object.keys(meta));
  const task = { sample_id: 'task', runs: ['st'], models: { 'm · st': {} } };
  assert.equal(runCoversTask(task, 'st'), true);
  assert.equal(runCoversTask(task, 'mt'), false);
  // The second model of the same run owes the task; the other run does not.
  assert.deepEqual(columnsOfTask(task, visible, meta), ['m · st', 'n · st']);
  // A column that has a result is kept whatever the list says.
  assert.deepEqual(columnsOfTask({ ...task, runs: [] }, visible, meta), ['m · st']);
  // Without the list (an older server) every column includes the task.
  assert.deepEqual(columnsOfTask({ sample_id: 'task', models: {} }, visible, meta), [...visible]);
});
