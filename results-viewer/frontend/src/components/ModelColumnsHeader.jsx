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

function abbreviateModel(name, maxLen = 18) {
  if (name.length <= maxLen) return name;
  // Try to keep last segment after last underscore or slash
  const sep = Math.max(name.lastIndexOf('_'), name.lastIndexOf('/'), name.lastIndexOf('-'));
  if (sep > 0 && name.length - sep <= maxLen) {
    return '…' + name.slice(sep);
  }
  return name.slice(0, maxLen - 1) + '…';
}

export default function ModelColumnsHeader({ visibleModels }) {
  const models = Array.from(visibleModels);
  if (models.length === 0) return <div className="model-columns-header" />;

  return (
    <div className="model-columns-header" id="model-columns-header">
      {/* Mirrors .sample-row-top so labels sit above dots */}
      <div className="sample-row-top" style={{ cursor: 'default', pointerEvents: 'none', padding: '0 0.75rem' }}>
        <span className="sample-row-id" style={{ visibility: 'hidden' }}>00000_0000</span>
        <div className="model-badges" style={{ marginLeft: 'auto' }}>
          {models.map(m => (
            <span className="model-badge-col" key={m}>
              <span className="model-column-label" title={m}>{abbreviateModel(m)}</span>
            </span>
          ))}
        </div>
      </div>
    </div>
  );
}
