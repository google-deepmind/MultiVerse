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

import React, { useState, useEffect, useLayoutEffect, useRef, useCallback } from 'react';
import { API_BASE } from '../constants.js';
import { TASK_SETTINGS, getTaskSetting } from '../hooks/useFilters.js';
import { copyText } from '../utils.js';
import { userGoalFields, joinLabels } from '../taskText.js';
import SampleDetail from './SampleDetail.jsx';
import Icon from './Icon.jsx';

const FOLD_TASK_TEXT_KEY = 'multiverse_fold_task_text';

// The task text above the trajectories: the user query, for a multi-turn task
// the user goal and the hidden information, and the expected agent approach.
// `rows` is a list of rows of one or two fields; two fields share a row.
// Folded, the text is one line, and the trajectories get the height. The
// choice is kept for the next sample and the next visit.
function TaskText({ rows }) {
  const [folded, setFolded] = useState(() => {
    try { return localStorage.getItem(FOLD_TASK_TEXT_KEY) === 'true'; } catch { return false; }
  });

  function toggleFolded() {
    setFolded(prev => {
      const next = !prev;
      try { localStorage.setItem(FOLD_TASK_TEXT_KEY, String(next)); } catch { /* Folding also works without browser storage. */ }
      return next;
    });
  }

  const fields = rows.flat();
  if (fields.length === 0) return null;
  const names = joinLabels(fields.map(({ label }) => label));
  const nameInSentence = joinLabels(fields.map(({ label }) => `the ${label.charAt(0).toLowerCase()}${label.slice(1)}`));

  if (folded) {
    return (
      <div className="detail-pane-task folded">
        <button
          type="button"
          className="detail-pane-fold-toggle"
          onClick={toggleFolded}
          aria-expanded={false}
          title={`Show ${nameInSentence}`}
        >
          <Icon name="chevron" width="16" height="16" />
          <span className="detail-pane-field-label">{names}</span>
          <span className="detail-pane-fold-preview">{String(fields[0].text).replace(/\s+/g, ' ')}</span>
        </button>
      </div>
    );
  }

  return (
    <div className="detail-pane-task">
      {rows.filter(row => row.length > 0).map(row => (
        <div key={row[0].key} className={`detail-pane-task-row${row.length > 1 ? ' detail-pane-task-row--pair' : ''}`}>
          {row.map(({ key, className, label, text }) => (
            <ExpandableField
              key={key}
              className={`detail-pane-field${className ? ` ${className}` : ''}`}
              label={label}
              text={text}
              onFold={key === fields[0].key ? toggleFolded : null}
              foldTitle={`Fold ${nameInSentence}`}
            />
          ))}
        </div>
      ))}
    </div>
  );
}

function ExpandableField({ className, label, text, onFold, foldTitle }) {
  const [expanded, setExpanded] = useState(false);
  const [overflowing, setOverflowing] = useState(false);
  const bodyRef = useRef(null);

  useLayoutEffect(() => {
    const el = bodyRef.current;
    if (!el) return;
    // When collapsed, scrollHeight > clientHeight means clamping is hiding lines.
    // Probe with the collapsed style temporarily applied via class state.
    setOverflowing(el.scrollHeight - el.clientHeight > 1);
  }, [text, expanded]);

  return (
    <div className={className}>
      <div className="detail-pane-field-row">
        {onFold ? (
          <button
            type="button"
            className="detail-pane-fold-toggle"
            onClick={onFold}
            aria-expanded={true}
            title={foldTitle}
          >
            <Icon name="chevron" width="16" height="16" />
            <span className="detail-pane-field-label">{label}</span>
          </button>
        ) : (
          <span className="detail-pane-field-label">{label}</span>
        )}
        {overflowing || expanded ? (
          <button
            className="detail-pane-field-toggle"
            onClick={() => setExpanded(e => !e)}
          >
            {expanded ? 'Show less' : 'Show more'}
          </button>
        ) : null}
      </div>
      <div
        ref={bodyRef}
        className={`detail-pane-field-body${expanded ? ' expanded' : ''}`}
      >
        {text}
      </div>
    </div>
  );
}

export default function DetailPane({ sampleId, dataVersion, allData, setAllData, csvData, visibleModels, modelsMeta, evalNames, onClose, hasMixedEvaluators }) {
  const [loading, setLoading] = useState(false);
  const [fetchError, setFetchError] = useState(null);
  // null, 'copied' or 'failed': what the last click on "Copy ID" did.
  const [copied, setCopied] = useState(null);
  const [showGold, setShowGold] = useState(() => {
    const v = localStorage.getItem('multiverse_show_gold');
    return v === null ? true : v === 'true';
  });

  function toggleGold() {
    setShowGold(prev => {
      const next = !prev;
      localStorage.setItem('multiverse_show_gold', String(next));
      return next;
    });
  }

  function handleCopy() {
    copyText(sampleId).then(ok => {
      setCopied(ok ? 'copied' : 'failed');
      setTimeout(() => setCopied(null), 1500);
    });
  }

  const sample = allData.find(s => s.sample_id === sampleId);

  useEffect(() => {
    if (!sample) return;
    const modelKeys = Object.keys(sample.models);
    if (modelKeys.length === 0) return;
    // Already fetched if any model has a 'logs' property
    if (sample.models[modelKeys[0]].hasOwnProperty('logs')) return;

    setLoading(true);
    setFetchError(null);
    fetch(`${API_BASE}/sample/${sampleId}`)
      .then(r => { if (!r.ok) throw new Error(r.statusText); return r.json(); })
      .then(fullSample => {
        setAllData(prev => prev.map(s => s.sample_id === sampleId ? fullSample : s));
      })
      .catch(e => setFetchError(e.message))
      .finally(() => setLoading(false));
    // A refresh replaces every case by its short form, without the logs, so
    // the open case is fetched again after it.
  }, [sampleId, dataVersion]);

  if (!sample) return null;

  const currentSample = allData.find(s => s.sample_id === sampleId) || sample;
  const taskSetting = getTaskSetting(currentSample);

  return (
    <div className="detail-pane">
      <div className="detail-pane-header">
        <span className="detail-pane-title">
          <span className="detail-pane-id">{sampleId}</span>
          <span className={`turn-type-badge ${currentSample.is_multiturn ? 'multi' : 'single'}`} style={{ marginLeft: '0.5em' }} title={TASK_SETTINGS.find(({ key }) => key === taskSetting).description}>
            {taskSetting}
          </span>
        </span>
        <div className="detail-pane-actions">
          {currentSample.gold && (
            <button
              className={`detail-pane-copy detail-pane-gold-toggle${showGold ? ' active' : ''}`}
              onClick={toggleGold}
              title="Show/hide the gold trajectory reference column"
            >
              {showGold ? '★ Gold' : '☆ Gold'}
            </button>
          )}
          <button
            className="detail-pane-copy"
            onClick={handleCopy}
            title="Copy sample ID"
          >
            {copied === 'copied' ? '✓ Copied' : copied === 'failed' ? 'Copy failed' : '⎘ Copy ID'}
          </button>
          <button className="detail-pane-close" onClick={onClose} title="Close detail">✕</button>
        </div>
      </div>
      <TaskText
        rows={[
          currentSample.query
            ? [{ key: 'query', className: 'detail-pane-query', label: 'User query', text: currentSample.query }]
            : [],
          // A multi-turn task: what the simulated user wants and knows. The
          // agent does not see it, so the trajectory does not show it.
          userGoalFields(currentSample),
          currentSample.case_description
            ? [{ key: 'case_description', label: 'Expected agent approach', text: currentSample.case_description }]
            : [],
        ]}
      />
      {loading ? (
        <div style={{ padding: '1rem' }} aria-busy="true">Loading details...</div>
      ) : fetchError ? (
        <div className="model-column-fail" style={{ padding: '1rem' }}>Error: {fetchError}</div>
      ) : (
        <SampleDetail
          sample={currentSample}
          visibleModels={visibleModels}
          csvData={csvData}
          modelsMeta={modelsMeta}
          evalNames={evalNames}
          hasMixedEvaluators={hasMixedEvaluators}
          showGold={showGold}
        />
      )}
    </div>
  );
}
