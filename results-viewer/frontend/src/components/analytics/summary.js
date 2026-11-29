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

import { getSampleModelStatus, runCoversTask } from '../../utils.js';
import { VERIFIERS } from '../../constants.js';

export const SETTINGS = [
  { key: 'ST', label: 'Single-turn' },
  { key: 'IF', label: 'Instruction following' },
  { key: 'MT', label: 'Multi-turn' },
  { key: 'MTIF', label: 'Multi-turn + instructions' },
];

// The four verification dimensions only; any other field of a saved result
// stays out of the analytics denominators.
export const CHECKS = VERIFIERS.map(({ key, label, metric, errorMetric }) => ({
  key,
  label,
  field: metric,
  errorField: errorMetric,
}));

export function settingFor(sample) {
  return sample.is_multiturn ? (sample.has_instructions ? 'MTIF' : 'MT') : (sample.has_instructions ? 'IF' : 'ST');
}

const isVerdict = value => typeof value === 'boolean';
const isError = value => value != null && value !== '' && value !== false && value !== 'None';
const rate = (numerator, denominator) => denominator > 0 ? numerator / denominator : null;

function cellOutcome(sample, key, metrics, csvData) {
  const info = sample.models?.[key];
  if (!info) return 'missing';
  // A case the run has not finished has no result, like a case that the
  // column does not contain.
  if (info.not_run) return 'missing';
  if (info.skipped || metrics.skipped === true) return 'skipped';
  if (isError(metrics.setup_errors)) return 'error';
  // A recorded failed requirement establishes failure even if another rater
  // did not return. Missing scores by themselves do not establish failure.
  if (CHECKS.some(check => metrics[check.field] === false)) return 'fail';
  if (CHECKS.some(check => check.errorField && isError(metrics[check.errorField]))) return 'unscored';
  if (!isVerdict(metrics.verifier_dblevel_outcome) || !isVerdict(metrics.final_assertion_outcome)) return 'unscored';
  return getSampleModelStatus(sample, key, csvData);
}

function emptyCounts(key) {
  return { key, total: 0, pass: 0, fail: 0, skipped: 0, errors: 0, missing: 0, unscored: 0, evaluated: 0, rate: null };
}

function countOutcome(counts, outcome) {
  counts.total++;
  if (outcome === 'skipped') { counts.skipped++; counts.errors++; }
  else if (outcome === 'error') counts.errors++;
  else counts[outcome]++;
  counts.evaluated = counts.pass + counts.fail;
  counts.rate = rate(counts.pass, counts.evaluated);
}

function nonnegativeNumber(value) {
  if (value == null || value === '' || typeof value === 'boolean') return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) && parsed >= 0 ? parsed : null;
}

// The runner writes MM:SS minutes (engine.get_elapsed_time). A unitless
// number is deliberately not interpreted as either seconds or minutes.
export function parseMinutes(value) {
  if (typeof value !== 'string') return null;
  const text = value.trim();
  const clock = /^(\d+):([0-5]\d)\s+minutes?$/i.exec(text);
  if (clock) return Number(clock[1]) + Number(clock[2]) / 60;
  const minutes = /^(\d+(?:\.\d+)?)\s*(?:minutes?|mins?)$/i.exec(text);
  if (minutes) return Number(minutes[1]);
  const seconds = /^(\d+(?:\.\d+)?)\s*(?:seconds?|secs?)$/i.exec(text);
  if (seconds) return Number(seconds[1]) / 60;
  return null;
}

const executionValues = () => ({ toolCalls: [], modelCalls: [], turns: [], minutes: [], total: 0 });

function addExecution(target, info) {
  target.total++;
  const values = {
    toolCalls: nonnegativeNumber(info.number_of_tool_calls),
    modelCalls: nonnegativeNumber(info.number_of_model_calls),
    turns: nonnegativeNumber(info.number_of_turns),
    minutes: nonnegativeNumber(info.time_taken_minutes) ?? parseMinutes(info.time_taken),
  };
  for (const [key, value] of Object.entries(values)) if (value != null) target[key].push(value);
}

function describe(values, total) {
  const sorted = [...values].sort((a, b) => a - b);
  const n = sorted.length;
  return {
    median: n ? (sorted[Math.floor((n - 1) / 2)] + sorted[Math.floor(n / 2)]) / 2 : null,
    mean: n ? sorted.reduce((sum, value) => sum + value, 0) / n : null,
    min: n ? sorted[0] : null,
    max: n ? sorted[n - 1] : null,
    observed: n,
    total,
  };
}

function finishExecution(values) {
  return Object.fromEntries(['toolCalls', 'modelCalls', 'turns', 'minutes'].map(key => [key, describe(values[key], values.total)]));
}

function emptyCheck(key) {
  return { key, pass: 0, fail: 0, applicable: 0, errors: 0, rate: null };
}

/** Summarize only supplied samples and columns. Rates are fractions, not %.
 * `errors` includes skipped/setup-error cells; `skipped` is its subcount.
 * `total = pass + fail + errors + missing + unscored` always holds.
 * Check `rate` is failure/applicable; outcome/service rates are pass/evaluated.
 * A service rate describes whole-task success when that service was used.
 */
export function summarize(samples, csvData = {}, visibleModels = new Set(), modelsMeta = {}) {
  const keys = [...visibleModels];
  const columns = keys.map(key => ({
    ...emptyCounts(key),
    label: modelsMeta[key]?.model_name || key,
    evalName: modelsMeta[key]?.eval_name || '',
    execution: executionValues(),
  }));
  const settings = SETTINGS.map(setting => ({ ...setting, tasks: 0, columns: keys.map(emptyCounts) }));
  const settingsByKey = Object.fromEntries(settings.map(setting => [setting.key, setting]));
  const checks = CHECKS.map(check => ({ ...check, ...emptyCheck(check.key), columns: keys.map(emptyCheck), failures: [], _failedIds: new Set() }));
  const overview = { ...emptyCounts('all'), tasks: samples.length, columns: keys.length };
  const consistency = { eligible: 0, excluded: 0, allPass: [], allFail: [], mixed: [] };
  const execution = executionValues();
  const services = new Map();

  for (const sample of samples) {
    const setting = settingsByKey[settingFor(sample)];
    setting.tasks++;
    const outcomes = [];
    keys.forEach((key, columnIndex) => {
      const info = sample.models?.[key];
      // The run of this column does not include the task: not a missing result.
      if (!info && !runCoversTask(sample, modelsMeta[key]?.eval_name)) return;
      const metrics = csvData[sample.sample_id]?.[key] || {};
      const outcome = cellOutcome(sample, key, metrics, csvData);
      outcomes.push(outcome);
      countOutcome(overview, outcome);
      countOutcome(columns[columnIndex], outcome);
      countOutcome(setting.columns[columnIndex], outcome);
      if (!info) return;
      addExecution(execution, info);
      addExecution(columns[columnIndex].execution, info);

      // Rater failures get their own count and are excluded from the known
      // verdict denominator. Never treat non-applicable/null as a pass.
      if (outcome !== 'skipped' && outcome !== 'error') {
        checks.forEach(check => {
          const perColumn = check.columns[columnIndex];
          if (check.errorField && isError(metrics[check.errorField])) {
            check.errors++; perColumn.errors++;
          } else if (isVerdict(metrics[check.field])) {
            const verdict = metrics[check.field] ? 'pass' : 'fail';
            check[verdict]++; perColumn[verdict]++;
            check.applicable++; perColumn.applicable++;
            if (verdict === 'fail' && !check._failedIds.has(sample.sample_id)) {
              check._failedIds.add(sample.sample_id);
              check.failures.push(sample);
            }
          }
        });
      }

      for (const name of new Set(info.tool_apis || [])) {
        if (!services.has(name)) services.set(name, { name, ...emptyCounts(name), columns: keys.map(emptyCounts), _taskIds: new Set() });
        const service = services.get(name);
        service._taskIds.add(sample.sample_id);
        countOutcome(service, outcome);
        countOutcome(service.columns[columnIndex], outcome);
      }
    });
    // Agreement needs two columns whose runs include the task.
    if (outcomes.length >= 2 && outcomes.every(outcome => outcome === 'pass' || outcome === 'fail')) {
      consistency.eligible++;
      if (outcomes.every(outcome => outcome === 'pass')) consistency.allPass.push(sample);
      else if (outcomes.every(outcome => outcome === 'fail')) consistency.allFail.push(sample);
      else consistency.mixed.push(sample);
    } else consistency.excluded++;
  }
  columns.forEach(column => { column.execution = finishExecution(column.execution); });
  checks.forEach(check => {
    check.rate = rate(check.fail, check.applicable);
    check.columns.forEach(column => { column.rate = rate(column.fail, column.applicable); });
    delete check._failedIds;
  });
  const serviceList = [...services.values()].map(service => {
    const { _taskIds, ...result } = service;
    return { ...result, tasks: _taskIds.size };
  }).sort((a, b) => b.evaluated - a.evaluated || a.name.localeCompare(b.name));
  return { columns, settings, overview, consistency, checks, services: serviceList, execution: finishExecution(execution) };
}
