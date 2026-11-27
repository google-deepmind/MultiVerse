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

import React from 'react';
import { VERIFIERS, TERMINATION_BADGE, getTerminationReason } from '../constants.js';
import { getSampleModelStatus, getVoteTally } from '../utils.js';
import { TASK_SETTINGS, getTaskSetting } from '../hooks/useFilters.js';
import '../cards.css';

// Show "{index}_{4-char-uuid-prefix}…" — e.g. "00042_8aa1…"
function shortId(sampleId) {
  const parts = sampleId.split('_');
  if (parts.length >= 2) {
    return `${parts[0]}_${parts[1].slice(0, 4)}…`;
  }
  return sampleId;
}

export default function SampleRow({ sample, visibleModels, csvData, modelsMeta, isSelected, onSelect }) {

  const models = Array.from(visibleModels);
  const taskSetting = getTaskSetting(sample);
  const taskSettingDescription = TASK_SETTINGS.find(({ key }) => key === taskSetting).description;

  // Per-model state used both for badges and card-level classification
  const modelStates = models.map(m => {
    const info = sample.models[m];
    if (!info) return { m, missing: true };
    const metrics = (csvData[sample.sample_id] && csvData[sample.sample_id][m]) || {};
    const harnessError = metrics['setup_errors'] != null && metrics['setup_errors'] !== '';
    const skipped = metrics['skipped'] === true || info.skipped;
    const termination = getTerminationReason(info, metrics);
    return { m, metrics, harnessError, skipped, termination };
  });

  // Card-level classification: are ALL present models non-results?
  const presentStates = modelStates.filter(s => !s.missing);
  const allHarness = presentStates.length > 0 && presentStates.every(s => s.harnessError);
  const allSkipped = presentStates.length > 0 && presentStates.every(s => s.skipped || s.harnessError);
  const cardClass = allHarness ? ' harness-failure'
                  : allSkipped ? ' all-skipped'
                  : '';

  // Describe only the visible results. Missing score fields are not evidence
  // of a failed execution; the existing scoring utility still decides every
  // result that has a recorded outcome.
  const counts = { pass: 0, fail: 0, error: 0, unscored: 0, missing: 0 };
  modelStates.forEach(({ m, missing, metrics, harnessError, skipped }) => {
    if (missing) { counts.missing++; return; }
    if (harnessError || skipped) { counts.error++; return; }
    const hasOutcome = VERIFIERS.some(ar => typeof metrics[ar.metric] === 'boolean');
    const hasRaterError = VERIFIERS.some(ar => ar.errorMetric && metrics[ar.errorMetric]);
    if (!hasOutcome) {
      counts[hasRaterError ? 'error' : 'unscored']++;
      return;
    }
    counts[getSampleModelStatus(sample, m, csvData)]++;
  });
  const outcomeParts = [
    counts.pass && `${counts.pass} passed`,
    counts.fail && `${counts.fail} failed`,
    counts.error && `${counts.error} ${counts.error === 1 ? 'error' : 'errors'}`,
    counts.unscored && `${counts.unscored} unscored`,
    counts.missing && `${counts.missing} missing`,
  ].filter(Boolean);
  const outcomeText = models.length === 0 ? 'No models visible'
    : counts.pass === models.length ? 'All passed'
    : outcomeParts.join(' · ');
  const outcomeTone = counts.fail ? 'fail' : counts.error ? 'error'
    : counts.unscored || counts.missing || models.length === 0 ? 'neutral' : 'pass';
  const outcomeDetail = [
    `${counts.pass} passed`, `${counts.fail} failed`, `${counts.error} errors`,
    `${counts.unscored} unscored`, `${counts.missing} missing`,
  ].join(', ');

  const badges = modelStates.map(({ m, missing, metrics = {}, harnessError, skipped, termination }) => {
    if (missing) return null;
    const meta = modelsMeta?.[m];

    const termBadge = termination === 'completed' ? null : TERMINATION_BADGE[termination];

    const pipData = VERIFIERS.map(ar => {
      if (harnessError) return { ar, pipClass: 'pip-harness', resultText: 'Harness error' };
      if (skipped)      return { ar, pipClass: 'pip-skipped', resultText: 'Skipped' };
      const errVal = ar.errorMetric && metrics[ar.errorMetric];
      if (errVal)        return { ar, pipClass: 'pip-error', resultText: `Rater error: ${errVal}` };
      const val = metrics[ar.metric];
      // Non-unanimous verifier votes get a ring so flaky verdicts stand out
      // in the grid; the tooltip carries the tally.
      const tally = ar.voteDim ? getVoteTally(metrics, ar.voteDim) : null;
      const splitClass = tally && tally.split ? ' pip-split' : '';
      const tallyText = tally ? ` (${tally.agree}/${tally.total} votes)` : '';
      if (val === true)  return { ar, pipClass: `pip-pass${splitClass}`, resultText: `Pass${tallyText}` };
      if (val === false) return { ar, pipClass: `pip-fail${splitClass}`, resultText: `Fail${tallyText}` };
      return { ar, pipClass: 'pip-null', resultText: 'N/A' };
    });

    const summaryHeader = harnessError ? `${m} ⚠ Harness error` : m;
    const summary = summaryHeader + '\n' + pipData.map(({ ar, resultText }) =>
      `${ar.label.padEnd(12)}${resultText}`
    ).join('\n');

    const pips = pipData.map(({ ar, pipClass, resultText }) => (
      <span key={ar.metric} className="sample-score-chip" title={`${ar.label}: ${resultText}`}>
        <span className={`autorater-pip ${pipClass}`} />
        <span>{ar.label}</span>
      </span>
    ));

    const accessibleSummary = termBadge ? `${summary}\n${termBadge.label}` : summary;
    return (
      <span key={m} className="model-badge-col" role="img" aria-label={accessibleSummary} title={accessibleSummary}>
        <span className="sample-model-label" aria-hidden="true">{meta?.model_name || m}</span>
        {meta?.eval_name && <span className="sample-model-eval" aria-hidden="true">{meta.eval_name}</span>}
        <span className="sample-model-scores" aria-hidden="true">
          <span className="autorater-pip-stack">{pips}</span>
          {termBadge && <span className="model-term-badge">{termBadge.icon}</span>}
        </span>
      </span>
    );
  });

  // Tool API tags
  const visibleModelNames = models.filter(m => sample.models[m]);
  const totalVisible = visibleModelNames.length;
  const toolApiCounts = {};
  visibleModelNames.forEach(m => {
    const apis = sample.models[m].tool_apis || [];
    apis.forEach(api => { toolApiCounts[api] = (toolApiCounts[api] || 0) + 1; });
  });
  const toolApiTags = Object.keys(toolApiCounts).sort().map(api => {
    const count = toolApiCounts[api];
    return (
      <span key={api} className="tool-api-tag">
        {api}
        {count < totalVisible && <span className="tool-api-count">{count}/{totalVisible}</span>}
      </span>
    );
  });

  return (
    <div
      className={`sample-row${isSelected ? ' selected' : ''}${cardClass}`}
      id={`row-${sample.sample_id}`}
      onClick={() => onSelect(sample.sample_id)}
      onKeyDown={e => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          onSelect(sample.sample_id);
        }
      }}
      role="button"
      tabIndex={0}
      aria-pressed={isSelected}
      aria-label={`Sample ${sample.sample_id}. ${taskSetting}: ${taskSettingDescription}. ${outcomeDetail}. ${(sample.query || 'No query available').slice(0, 180)}`}
    >
      <div className="sample-header">
        <div className="sample-row-top">
          <span className="sample-row-id" title={sample.sample_id}>
            {shortId(sample.sample_id)}
            <span className={`turn-type-badge ${sample.is_multiturn ? 'multi' : 'single'}`} title={taskSettingDescription}>
              {taskSetting}
            </span>
          </span>
          <span className={`sample-outcome sample-outcome--${outcomeTone}`} title={outcomeDetail}>
            {outcomeTone === 'pass' && <span aria-hidden="true">✓ </span>}{outcomeText}
          </span>
        </div>
        <div className="sample-row-body">
          <p className={`sample-row-query${sample.query ? '' : ' sample-row-query--empty'}`}>
            {sample.query || 'No query available for this sample.'}
          </p>
        </div>
        <div className="sample-row-tools">
          {allHarness && <span className="harness-badge">Harness error</span>}
          {!allHarness && allSkipped && <span className="error-badge">Execution error</span>}
          {toolApiTags.length > 0 && <div className="tool-api-tags">{toolApiTags}</div>}
        </div>
        <div className="sample-row-footer">
          <div className="model-badges" aria-label="Verifier outcomes by model">{badges}</div>
        </div>
      </div>
    </div>
  );
}
