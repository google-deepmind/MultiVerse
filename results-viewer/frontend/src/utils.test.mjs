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
import { VERIFIERS, AUTORATER_METRIC_MAP, TERMINATION_BADGE, getTerminationDetails, getTerminationReason, getNotRunState } from './constants.js';
import { getSampleModelStatus, getVoteTally, hasSplitVotes, runCoversTask, columnsOfTask } from './utils.js';

const sample = { sample_id: 'task', models: { run: {} } };
const passed = { final_assertion_outcome: true, autorater_dblevel_outcome: true };
const status = metrics => getSampleModelStatus(sample, 'run', { task: { run: metrics } });
// `extra` is not one of the four verifiers.
const withExtraDimension = {
  ...passed,
  autorater_extra_outcome: false,
  autorater_extra_error: 'Extra dimension error',
  autorater_votes: [true, false, true].map((outcome, index) => ({ pass: index + 1, extra: { outcome } })),
};

test('viewer exposes exactly the requested four verifier names in order', () => {
  assert.deepEqual(VERIFIERS.map(v => v.label), ['Assertion', 'DB State', 'Response', 'Instruction']);
  assert.deepEqual(Object.keys(AUTORATER_METRIC_MAP), ['assertion', 'dblevel', 'inspection', 'rubrics']);
});

test('failures and errors of a dimension outside the four verifiers cannot overturn verifier passes', () => {
  assert.equal(status(withExtraDimension), 'pass');
  for (const verifier of VERIFIERS) {
    assert.equal(status({ ...withExtraDimension, [verifier.metric]: false }), 'fail', verifier.label);
  }
});

test('only LLM verifier disagreements count as split votes', () => {
  assert.equal(hasSplitVotes(withExtraDimension), false);
  assert.equal(getVoteTally(withExtraDimension, 'extra'), null);
  const verifierVotes = {
    ...withExtraDimension,
    autorater_votes: withExtraDimension.autorater_votes.map(vote => ({ ...vote, dblevel: vote.extra })),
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
  assert.equal(getNotRunState(waiting.models.run).label, 'No result yet');
  assert.equal(getNotRunState({ not_run: 'evaluation_interrupted' }).label, 'Run interrupted');
  assert.equal(getNotRunState({ not_run: 'evaluation_interrupted_cleanup_failed' }).label, 'Run interrupted');
  assert.equal(getNotRunState({ skipped: true }), null);
  assert.equal(getNotRunState(undefined), null);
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
