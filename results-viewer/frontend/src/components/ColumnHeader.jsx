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

import React, { useState } from 'react';
import { getSampleModelStatus, escapeHtml, getEvalColor, getVoteTally } from '../utils.js';
import { VERIFIERS, getTerminationDetails } from '../constants.js';
import MetricPopup from './MetricPopup.jsx';

// Metric label -> key inside each verifier_votes entry (Assertion is
// deterministic, no votes).
const VOTE_DIM_BY_LABEL = Object.fromEntries(
  VERIFIERS.filter(({ voteDim }) => voteDim).map(({ label, voteDim }) => [label, voteDim])
);

// Mirrors rubric_generator.py:66 — keep only chunks whose applicable rubrics
// the instruction verifier would actually see, and return them grouped by parent
// instruction. Empty array means no applicable instruction rubrics exist.
function extractApplicableInstructionRubrics(developerInstructions) {
  if (!Array.isArray(developerInstructions)) return null;
  const groups = [];
  for (const chunk of developerInstructions) {
    if (!chunk || !Array.isArray(chunk.rubrics)) continue;
    const applicable = chunk.rubrics.filter(r => r && r.applicable === true);
    if (applicable.length === 0) continue;
    groups.push({ instruction: chunk.instruction || '(no instruction text)', rubrics: applicable });
  }
  return groups.length ? groups : null;
}

export default function ColumnHeader({ modelName, modelDisplayName, evalName, evalNames, csvMetrics, sample, csvData, isSkipped, notRun, hasMixedEvaluators }) {
  const [popup, setPopup] = useState(null);
  const termination = getTerminationDetails(sample.models?.[modelName], csvMetrics);
  const terminationBadge = termination && termination.category !== 'completed' ? (
    <button
      type="button"
      className="model-term-badge"
      style={{ color: 'inherit', background: 'transparent', border: 0, padding: '0.25rem', cursor: 'pointer' }}
      title={termination.title}
      onClick={e => {
        const rect = e.currentTarget.getBoundingClientRect();
        setPopup({ title: termination.label, text: termination.title, position: { top: rect.bottom + 5, left: rect.left } });
      }}
    >
      {termination.icon} {termination.label}
    </button>
  ) : null;
  const metricPopup = popup && <MetricPopup {...popup} onClose={() => setPopup(null)} />;

  const displayName = modelDisplayName || modelName;
  const evalBadge = evalName ? (
    <span className="eval-badge" style={{ background: getEvalColor(evalName, evalNames) }} title={`From eval: ${evalName}`}>
      {evalName}
    </span>
  ) : null;

  // A case the run has not finished has neither a verdict nor verifier scores.
  if (notRun) {
    return (
      <div className="column-header">
        <div className="header-top-row">
          <h5 className="model-name-title">{displayName}{evalBadge}</h5>
          <div className="overall-status overall-status--not-run" title={notRun.description}>{notRun.label.toUpperCase()}</div>
        </div>
      </div>
    );
  }

  if (isSkipped) {
    return (
      <>
        <div className="column-header">
          <div className="header-top-row">
            <h5 className="model-name-title">{displayName}{evalBadge}</h5>
            {terminationBadge}
            <div className="overall-status" style={{ background: '#c62828' }}>ERROR</div>
          </div>
        </div>
        {metricPopup}
      </>
    );
  }

  const results = {
    'Assertion': csvMetrics['final_assertion_errors'],
    'DB State': csvMetrics['verifier_dblevel_output_text'],
    'Response': csvMetrics['verifier_final_response_output_text'],
    'Instruction': csvMetrics['verifier_instruction_output_text'],
  };

  const raterErrors = Object.fromEntries(
    VERIFIERS.filter(({ errorMetric }) => errorMetric).map(({ label, errorMetric }) => [label, csvMetrics[errorMetric]])
  );

  const verificationCode = csvMetrics['assertion_code'];
  const hasAssertionCode = verificationCode && verificationCode !== 'None' && verificationCode.trim() !== '';
  const assertionFailingLine = csvMetrics['assertion_failing_line'];

  const isPass = getSampleModelStatus(sample, modelName, csvData) === 'pass';
  const overallColor = isPass ? '#2e7d32' : '#c62828';
  const overallText = isPass ? 'PASS' : 'FAIL';

  // Per-pass votes for one metric, as self-contained {voter_id, output_text, verdict}
  // entries for the popup. null when the result predates majority voting.
  function votesForLabel(label) {
    const dim = VOTE_DIM_BY_LABEL[label];
    const votes = csvMetrics['verifier_votes'];
    if (!dim || !Array.isArray(votes)) return null;
    const entries = votes
      .filter(v => v && v[dim] && (v[dim].verdict != null || v[dim].output_text != null))
      .map(v => ({ voter_id: v.voter_id, ...v[dim] }));
    return entries.length > 0 ? entries : null;
  }

  function handleMetricClick(e, label, val) {
    const resultText = results[label];
    const hasResult = resultText && resultText !== 'None' && resultText.trim() !== '' && resultText !== '[]';
    const votes = votesForLabel(label);
    // DB State and Assertion always open the popup so their code/diff links
    // are reachable even when the rater produced no commentary (passing case).
    if (!hasResult && !votes && label !== 'DB State' && !(label === 'Assertion' && hasAssertionCode)) return;

    const dim = VOTE_DIM_BY_LABEL[label];
    const representerVoterId = dim ? csvMetrics[`verifier_${dim}_majority_vote_verdict_representer`] : null;
    const rect = e.currentTarget.getBoundingClientRect();
    setPopup({
      title: label,
      text: hasResult ? resultText : '(no verifier commentary)',
      position: { top: rect.bottom + 5, left: rect.left },
      sampleId: (label === 'Assertion' && hasAssertionCode) || label === 'DB State'
        ? sample.sample_id
        : null,
      model: modelName,
      failingLine: assertionFailingLine && assertionFailingLine !== 'None' ? String(assertionFailingLine) : null,
      referenceFinalAnswer: label === 'Response' ? csvMetrics['reference_response'] : null,
      applicableInstructionRubrics: label === 'Instruction' ? extractApplicableInstructionRubrics(csvMetrics['developer_instructions']) : null,
      votes,
      representerVoterId: representerVoterId != null ? Number(representerVoterId) : null,
    });
  }

  function renderMetric(val, label) {
    const raterError = raterErrors[label];
    const hasRaterError = raterError && raterError !== 'None' && raterError.trim() !== '';

    if (hasRaterError) {
      return (
        <div
          className="metric-item metric-item--rater-error"
          key={label}
          title="Click for error details"
          style={{ cursor: 'pointer' }}
          onClick={e => {
            const rect = e.currentTarget.getBoundingClientRect();
            setPopup({
              title: `${label}: verifier error`,
              text: raterError,
              position: { top: rect.bottom + 5, left: rect.left },
              sampleId: null,
              model: modelName,
              failingLine: null,
            });
          }}
        >
          <span>{label}</span>
          <span style={{ fontSize: '1.1em' }}>⚠</span>
        </div>
      );
    }

    if (val === undefined || val === null) {
      // DB State stays clickable even when the rater didn't run, so the
      // 3-way DB diff link is reachable from the JSON-level data alone.
      const clickable = label === 'DB State';
      return (
        <div
          className="metric-item"
          key={label}
          onClick={clickable ? e => handleMetricClick(e, label, val) : undefined}
          style={clickable ? { cursor: 'pointer' } : undefined}
          title={clickable ? 'Click for details' : undefined}
        >
          <span>{label}</span>
          <span style={{ color: 'gray' }} title="Not Evaluated">-</span>
        </div>
      );
    }
    const color = val ? 'var(--success)' : 'var(--failure)';
    const icon = val ? '✓' : '✗';
    const resultText = results[label];
    const hasResult = resultText && resultText !== 'None' && resultText.trim() !== '' && resultText !== '[]';
    const dim = VOTE_DIM_BY_LABEL[label];
    const tally = dim ? getVoteTally(csvMetrics, dim) : null;
    // DB State is always clickable so the 3-way diff link is reachable.
    // Assertion is clickable whenever verification code exists, so the
    // "View assertion code" link is reachable on passing rows too. Voted
    // metrics are clickable so the per-pass rationales are reachable.
    const clickable = hasResult || !!tally || label === 'DB State' || (label === 'Assertion' && hasAssertionCode);

    return (
      <div
        className={`metric-item${tally?.split ? ' metric-item--split' : ''}`}
        key={label}
        onClick={clickable ? e => handleMetricClick(e, label, val) : undefined}
        style={clickable ? { cursor: 'pointer' } : undefined}
        title={tally?.split ? `Split votes: ${tally.agree}/${tally.total} agree. Click for details` : clickable ? 'Click for details' : undefined}
      >
        <span>{label}</span>
        <span style={{ color, fontWeight: 'bold' }}>
          {icon}
          {tally && (
            <span
              className={`vote-tally${tally.split ? ' vote-tally--split' : ''}`}
              title={`${tally.agree}/${tally.total} verifier votes agree`}
            >
              {tally.agree}/{tally.total}
            </span>
          )}
        </span>
      </div>
    );
  }

  return (
    <>
      <div className="column-header">
        <div className="header-top-row">
          <h5 className="model-name-title">{displayName}{evalBadge}</h5>
          {terminationBadge}
          <div className="overall-status" style={{ background: overallColor }}>{overallText}</div>
        </div>
        {hasMixedEvaluators && csvMetrics['verifier_model'] && (
          <div className="evaluator-model-label">Verifier model: {csvMetrics['verifier_model']}</div>
        )}
        {(() => {
          const md = sample.models?.[modelName] || {};
          const items = [];
          if (md.time_taken) items.push(['Time', md.time_taken]);
          if (md.number_of_turns != null) items.push(['Turns', md.number_of_turns]);
          if (md.number_of_steps != null) items.push(['Steps', md.number_of_steps]);
          if (md.number_of_model_calls != null) items.push(['Model calls', md.number_of_model_calls]);
          if (md.number_of_tool_calls != null) items.push(['Tool calls', md.number_of_tool_calls]);
          if (items.length === 0) return null;
          return (
            <div className="model-run-stats">
              {items.map(([k, v]) => (
                <span className="model-run-stat" key={k}>
                  <span className="model-run-stat-label">{k}</span>
                  <span className="model-run-stat-value">{v}</span>
                </span>
              ))}
            </div>
          );
        })()}
        <div className="model-metrics-display">
          {VERIFIERS.map(({ metric, label }) => renderMetric(csvMetrics[metric], label))}
        </div>
      </div>
      {metricPopup}
    </>
  );
}
