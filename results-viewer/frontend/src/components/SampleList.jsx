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
import SampleRow from './SampleRow.jsx';

export default function SampleList({ filteredData, visibleModels, csvData, modelsMeta, selectedId, onSelect }) {
  if (!filteredData || filteredData.length === 0) {
    return (
      <div className="sample-empty-state" role="status">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.5" aria-hidden="true">
          <circle cx="10.5" cy="10.5" r="6.5" />
          <path d="m16 16 4 4M8 10.5h5" />
        </svg>
        <h2>No matching samples</h2>
        <p>Try a different search or clear your filters to see more results.</p>
      </div>
    );
  }

  return (
    <>
      {filteredData.map(sample => (
        <SampleRow
          key={sample.sample_id}
          sample={sample}
          visibleModels={visibleModels}
          csvData={csvData}
          modelsMeta={modelsMeta}
          isSelected={selectedId === sample.sample_id}
          onSelect={onSelect}
        />
      ))}
    </>
  );
}
