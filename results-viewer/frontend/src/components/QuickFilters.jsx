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
import Icon from './Icon.jsx';

// The search box and the three one-click filters. They sit under the name of
// the page in the header, so they take no row of their own.
export default function QuickFilters({
  searchText,
  setSearchText,
  showDivergencesOnly,
  showFailedOnly,
  showSplitVotesOnly,
  setShowDivergencesOnly,
  setShowFailedOnly,
  setShowSplitVotesOnly,
}) {
  return (
    <div className="quick-filters">
      <label className="search-field">
        <Icon name="search" />
        <input
          type="search"
          className="search-input"
          placeholder="Search queries or sample ID…"
          aria-label="Search queries or sample ID"
          value={searchText}
          onChange={e => setSearchText(e.target.value)}
        />
      </label>
      <div className="quick-filter-pills">
        <button
          className={`filter-pill filter-pill--diverge${showDivergencesOnly ? ' active' : ''}`}
          onClick={() => setShowDivergencesOnly(v => !v)}
          aria-pressed={showDivergencesOnly}
          title="Show only samples where models disagree"
        >
          Divergences
        </button>
        <button
          className={`filter-pill filter-pill--fail${showFailedOnly ? ' active' : ''}`}
          onClick={() => setShowFailedOnly(v => !v)}
          aria-pressed={showFailedOnly}
          title="Show only samples with at least one failure"
        >
          Failed only
        </button>
        <button
          className={`filter-pill filter-pill--split${showSplitVotesOnly ? ' active' : ''}`}
          onClick={() => setShowSplitVotesOnly(v => !v)}
          aria-pressed={showSplitVotesOnly}
          title="Show only samples where the verifier votes were not unanimous (e.g. 2/3) for some model and dimension"
        >
          Split votes
        </button>
      </div>
    </div>
  );
}
