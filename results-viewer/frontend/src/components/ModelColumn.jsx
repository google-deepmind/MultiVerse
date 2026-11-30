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
import { getTerminationDetails, getNotRunState } from '../constants.js';
import { getSampleModelStatus } from '../utils.js';
import ColumnHeader from './ColumnHeader.jsx';
import ChatView from './ChatView.jsx';
import DiffView from './DiffView.jsx';
import JsonView from './JsonView.jsx';

export default function ModelColumn({ modelName, modelDisplayName, evalName, evalNames, modelData, csvMetrics, sampleId, sample, csvData, hasMixedEvaluators }) {
  const [activeTab, setActiveTab] = useState('chat');

  // A case the run has not finished has no result file and is not an error.
  const notRun = getNotRunState(modelData);
  const isHarness = !notRun && csvMetrics['setup_errors'] != null && csvMetrics['setup_errors'] !== '';
  const isSkipped = !notRun && (isHarness || csvMetrics['skipped'] === true || modelData.skipped);

  const termination = getTerminationDetails(modelData, csvMetrics);
  const failureReason = modelData.termination_error || modelData.skip_reason
    || csvMetrics.termination_error || csvMetrics.skip_reason || csvMetrics.setup_errors || 'No diagnostic was recorded.';

  const successClass = getSampleModelStatus(sample, modelName, csvData) === 'pass'
    ? 'model-column-pass'
    : 'model-column-fail';

  return (
    <div className={`model-column ${successClass}`} style={isSkipped ? { borderLeft: '4px solid var(--danger)' } : undefined}>
      <ColumnHeader
        modelName={modelName}
        modelDisplayName={modelDisplayName}
        evalName={evalName}
        evalNames={evalNames}
        csvMetrics={csvMetrics}
        sample={sample}
        csvData={csvData}
        isSkipped={Boolean(isSkipped)}
        notRun={notRun}
        hasMixedEvaluators={hasMixedEvaluators}
      />
      {notRun && (
        <div className="model-column-not-run">
          <strong>{notRun.label}</strong>
          <p>{notRun.description}</p>
        </div>
      )}
      {isSkipped && (
        <div style={{ padding: '1rem', color: 'var(--muted-color)' }}>
          <div style={{ fontWeight: 'bold', marginBottom: '0.5rem', color: 'var(--danger)' }}>
            {termination?.label || 'Execution error'}
          </div>
          {termination?.fields.length > 0 && <div style={{ fontSize: '0.8rem', marginBottom: '0.5rem' }}>{termination.fields.join(' · ')}</div>}
          <div style={{ fontSize: '0.85rem', background: 'rgba(198,40,40,0.1)', padding: '0.75rem', borderRadius: '4px', textAlign: 'left', wordBreak: 'break-word', whiteSpace: 'pre-wrap' }}>
            {failureReason}
          </div>
        </div>
      )}
      <div className="column-tabs">
        <button
          className={`tab-btn${activeTab === 'chat' ? ' active' : ''}`}
          onClick={() => setActiveTab('chat')}
        >Chat</button>
        <button
          className={`tab-btn${activeTab === 'diff' ? ' active' : ''}`}
          onClick={() => setActiveTab('diff')}
        >State Diff</button>
        <button
          className={`tab-btn${activeTab === 'json' ? ' active' : ''}`}
          onClick={() => setActiveTab('json')}
        >JSON</button>
      </div>
      <div className="column-content">
        {activeTab === 'chat' && modelData.logs && (
          <ChatView logs={modelData.logs} />
        )}
        {activeTab === 'diff' && (
          <DiffView initialDb={modelData.initial_db} finalDb={modelData.final_db} />
        )}
        {activeTab === 'json' && (
          <JsonView modelData={modelData} />
        )}
      </div>
    </div>
  );
}
