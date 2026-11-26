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
import ChatView from './ChatView.jsx';

// Sample-level reference trajectory, rendered once as the leading column in the
// comparison grid (gold is identical across model columns, so it is not
// duplicated per model). Reuses ChatView: the backend pre-shapes the gold steps
// into the same `logs` format model transcripts use.
export default function GoldColumn({ gold }) {
  if (!gold) return null;

  const stats = [];
  if (gold.tool_call_count != null && gold.tool_call_count !== '') {
    stats.push(`${gold.tool_call_count} API calls`);
  }
  if (gold.step_count != null) {
    stats.push(`${gold.step_count} steps`);
  }

  const hasLogs = Array.isArray(gold.logs) && gold.logs.length > 0;

  return (
    <div className="model-column gold-column">
      <div className="column-header gold-column-header">
        <div className="header-top-row">
          <h5 className="model-name-title">★ Gold trajectory</h5>
          <div className="overall-status gold-status">REFERENCE</div>
        </div>
        {stats.length > 0 && (
          <div className="model-run-stats">
            {stats.map((s, i) => <span key={i}>{s}</span>)}
          </div>
        )}
      </div>
      <div className="column-content">
        {hasLogs ? (
          <ChatView logs={gold.logs} />
        ) : (
          <div style={{ padding: '1rem', color: 'var(--muted-color)' }}>
            No gold steps recorded.
          </div>
        )}
      </div>
    </div>
  );
}
