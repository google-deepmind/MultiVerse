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
import { VERIFIERS, TERMINATION_BADGE, getTerminationReason, getNotRunState } from '../constants.js';
import { columnsOfTask, getCellOutcome, getVerifierDiagnostic, getVerifierIssue, getVoteTally, hasSetupError } from '../utils.js';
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

  // Only the columns whose run includes this task: a run on another task set
  // is not missing a result for it.
  const models = columnsOfTask(sample, visibleModels, modelsMeta);
  const taskSetting = getTaskSetting(sample);
  const taskSettingDescription = TASK_SETTINGS.find(({ key }) => key === taskSetting).description;

  // Per-model state used both for badges and card-level classification
  const modelStates = models.map(m => {
    const info = sample.models[m];
    const outcome = getCellOutcome(sample, m, csvData);
    if (!info) return { m, outcome, missing: true };
    const metrics = (csvData[sample.sample_id] && csvData[sample.sample_id][m]) || {};
    // A case the run has not finished has no result file and is not an error.
    const notRun = getNotRunState(info);
    if (notRun) return { m, outcome, metrics, notRun, harnessError: false, skipped: false, termination: null };
    const harnessError = outcome === 'error' && hasSetupError(metrics);
    const skipped = metrics['skipped'] === true || info.skipped;
    const termination = getTerminationReason(info, metrics);
    return { m, outcome, metrics, harnessError, skipped, termination };
  });

  // Card-level classification: are ALL present models non-results?
  const presentStates = modelStates.filter(s => !s.missing);
  const allHarness = presentStates.length > 0 && presentStates.every(s => s.harnessError);
  const allSkipped = presentStates.length > 0 && presentStates.every(s => s.skipped || s.harnessError);
  const allNotRun = presentStates.length > 0 && presentStates.every(s => s.notRun);
  const cardClass = allHarness ? ' harness-failure'
                  : allSkipped ? ' all-skipped'
                  : allNotRun ? ' all-not-run'
                  : '';

  // Why a card has no query to show. A run copies the query into each result
  // file, and the viewer reads it from the task files of the run when no
  // result file has it.
  const noQueryText = allNotRun
    ? 'The query is not shown: this case has no result file yet, and the task files of the run are not available here.'
    : 'The query is not shown: no result file of this case records it, and the task files of the run are not available here.';

  // Describe only the visible results. Missing score fields are not evidence
  // of a failed execution; the existing scoring utility still decides every
  // result that has a recorded outcome.
  const counts = { pass: 0, fail: 0, error: 0, unscored: 0, not_finished: 0, missing: 0 };
  modelStates.forEach(({ outcome }) => { counts[outcome]++; });
  const outcomeParts = [
    counts.pass && `${counts.pass} passed`,
    counts.fail && `${counts.fail} failed`,
    counts.error && `${counts.error} ${counts.error === 1 ? 'error' : 'errors'}`,
    counts.unscored && `${counts.unscored} unscored`,
    counts.not_finished && `${counts.not_finished} not finished`,
    counts.missing && `${counts.missing} missing`,
  ].filter(Boolean);
  // One column gets the state as a word; several get the counts.
  const soleState = counts.pass ? 'Passed' : counts.fail ? 'Failed' : counts.error ? 'Error'
    : counts.unscored ? 'Unscored' : counts.not_finished ? 'Not finished' : 'Missing';
  const outcomeText = models.length === 0 ? 'No models visible'
    : models.length === 1 ? soleState
    : counts.pass === models.length ? 'All passed'
    : outcomeParts.join(' · ');
  const outcomeTone = counts.fail ? 'fail' : counts.error ? 'error'
    : counts.unscored || counts.not_finished || counts.missing || models.length === 0 ? 'neutral' : 'pass';
  const outcomeDetail = [
    `${counts.pass} passed`, `${counts.fail} failed`, `${counts.error} errors`,
    `${counts.unscored} unscored`, `${counts.not_finished} not finished by the run`,
    `${counts.missing} missing`,
  ].join(', ');
  // Why the case is not finished, for the tooltip of the outcome.
  const notRunState = allNotRun ? presentStates[0].notRun : null;

  const badges = modelStates.map(({ m, missing, metrics = {}, harnessError, skipped, termination, notRun }) => {
    if (missing) return null;
    const meta = modelsMeta?.[m];

    const termBadge = termination === 'completed' ? null : TERMINATION_BADGE[termination];

    const pipData = VERIFIERS.map(ar => {
      if (notRun)       return { ar, pipClass: 'pip-null', resultText: notRun.label };
      if (harnessError && skipped) return { ar, pipClass: 'pip-harness', resultText: 'Harness error' };
      if (skipped)      return { ar, pipClass: 'pip-skipped', resultText: 'Skipped' };
      const issue = getVerifierIssue(metrics, ar);
      if (issue === 'unresolved') return { ar, pipClass: 'pip-null', resultText: 'Unresolved after scoring error' };
      if (issue === 'error') {
        return { ar, pipClass: 'pip-error', resultText: `Verifier error: ${getVerifierDiagnostic(metrics, ar)}` };
      }
      const val = metrics[ar.metric];
      // Verifier votes that were not unanimous show their tally, such as
      // 2/3, beside the name: visible, but not marked as a problem.
      const tally = ar.voteDim ? getVoteTally(metrics, ar.voteDim) : null;
      const split = tally && tally.split ? tally : null;
      const tallyText = tally ? ` (${tally.agree}/${tally.total} votes)` : '';
      if (val === true)  return { ar, pipClass: 'pip-pass', split, resultText: `Pass${tallyText}` };
      if (val === false) return { ar, pipClass: 'pip-fail', split, resultText: `Fail${tallyText}` };
      return { ar, pipClass: 'pip-null', resultText: 'N/A' };
    });

    const summaryHeader = hasSetupError(metrics) ? `${m}\nSetup diagnostic: ${metrics.setup_errors}` : m;
    const summary = summaryHeader + '\n' + pipData.map(({ ar, resultText }) =>
      `${ar.label.padEnd(12)}${resultText}`
    ).join('\n');

    const pips = pipData.map(({ ar, pipClass, split, resultText }) => (
      <span key={ar.metric} className={`sample-score-chip${split ? ' sample-score-chip--split' : ''}`} title={`${ar.label}: ${resultText}`}>
        <span className={`verifier-pip ${pipClass}`} />
        <span>{ar.label}</span>
        {split && <span className="sample-score-tally">{split.agree}/{split.total}</span>}
      </span>
    ));

    const accessibleSummary = termBadge ? `${summary}\n${termBadge.label}` : summary;
    return (
      <span key={m} className="model-badge-col" role="img" aria-label={accessibleSummary} title={accessibleSummary}>
        <span className="sample-model-label" aria-hidden="true">{meta?.model_name || m}</span>
        {meta?.eval_name && <span className="sample-model-eval" aria-hidden="true">{meta.eval_name}</span>}
        <span className="sample-model-scores" aria-hidden="true">
          <span className="verifier-pip-stack">
            {pips}
            {/* How the run ended when it did not complete, named in words:
                the icon alone does not say it. */}
            {termBadge && (
              <span className="sample-score-chip sample-term-chip" title={termBadge.description}>
                <span>{termBadge.icon}</span>
                <span>{termBadge.label}</span>
              </span>
            )}
          </span>
        </span>
      </span>
    );
  });

  // Services used by each visible model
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
      aria-label={`Sample ${sample.sample_id}. ${taskSetting}: ${taskSettingDescription}. ${outcomeDetail}. ${(sample.query || noQueryText).slice(0, 180)}`}
    >
      <div className="sample-header">
        <div className="sample-row-top">
          <span className="sample-row-id" title={sample.sample_id}>
            {shortId(sample.sample_id)}
            <span className={`turn-type-badge ${sample.is_multiturn ? 'multi' : 'single'}`} title={taskSettingDescription}>
              {taskSetting}
            </span>
          </span>
          <span className={`sample-outcome sample-outcome--${outcomeTone}`} title={notRunState ? notRunState.description : outcomeDetail}>
            {outcomeTone === 'pass' && <span aria-hidden="true">✓ </span>}{outcomeText}
          </span>
        </div>
        <div className="sample-row-body">
          <p className={`sample-row-query${sample.query ? '' : ' sample-row-query--empty'}`}>
            {sample.query || noQueryText}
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
