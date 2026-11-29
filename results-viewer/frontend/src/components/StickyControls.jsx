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
import DropdownFilter from './DropdownFilter.jsx';
import Icon from './Icon.jsx';
import { VERIFIERS, TERMINATION_BADGE, getTerminationReason } from '../constants.js';
import { TASK_SETTINGS, getTaskSetting } from '../hooks/useFilters.js';

// An estimated duration in hours and minutes: "5 h 18 min", "40 min".
function formatDuration(seconds) {
  const minutes = Math.max(1, Math.round(seconds / 60));
  const hours = Math.floor(minutes / 60);
  return hours > 0 ? `${hours} h ${minutes % 60} min` : `${minutes} min`;
}

// A time of day with its date, in 24 hours and the reader's time zone: "Nov 29, 18:26".
function formatTime(date) {
  return date.toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
}

export default function StickyControls({
  showFailedOnly,
  showDivergencesOnly,
  showSplitVotesOnly,
  activeEvalFilters,
  activeActionModelFilters,
  activeAutoraterFilters,
  activeToolApiFilters,
  activeTaskSettingFilters,
  activeTerminationFilters,
  toggleEvalFilter,
  toggleActionModelFilter,
  toggleAutoraterFilter,
  toggleToolApiFilter,
  toggleTaskSettingFilter,
  toggleTerminationFilter,
  allToolApis,
  allEvalNames,
  allActionModels,
  filteredData,
  filteredStats,
  notStartedRuns,
  timeLeft,
  allData,
  csvData,
  visibleModels,
  searchText,
  sortBy,
  setSortBy,
  clearAllFilters,
}) {
  const N = allData.length;
  const models = [...(visibleModels || [])];

  // Disabled state is based on allData (static), so activating a filter doesn't
  // immediately disable itself because all *filtered* rows share the same value.

  // For each autorater: disable if no rows have failures or all rows do
  const autoraterItems = VERIFIERS.map(({ key, label, metric }) => {
    const item = { key, label };
    const hasFailing = sample => {
      const sampleCsv = (csvData && csvData[sample.sample_id]) || {};
      return models.some(m => sampleCsv[m] && sampleCsv[m][metric] === false);
    };
    const anyFail = N > 0 && allData.some(hasFailing);
    const allFail = N > 0 && allData.every(hasFailing);
    if (!anyFail) return { ...item, disabled: !activeAutoraterFilters.has(item.key), tooltip: 'No rows have failures for this auto-rater' };
    if (allFail)  return { ...item, disabled: !activeAutoraterFilters.has(item.key), tooltip: 'All rows have this failure' };
    return item;
  });

  const taskSettingCounts = { ST: 0, IF: 0, MT: 0, MTIF: 0 };
  allData.forEach(sample => taskSettingCounts[getTaskSetting(sample)]++);
  const taskSettingItems = TASK_SETTINGS.map(({ key, description }) => ({
    key,
    label: `${key} (${taskSettingCounts[key]})`,
    tooltip: description,
    disabled: taskSettingCounts[key] === 0 && !activeTaskSettingFilters.has(key),
  }));

  // Tool APIs: disable if no rows use it or all rows use it
  const toolApiItems = allToolApis.map(api => {
    const usesApi = s => Object.values(s.models).some(m => (m.tool_apis || []).includes(api));
    const anyUse = N > 0 && allData.some(usesApi);
    const allUse = N > 0 && allData.every(usesApi);
    if (!anyUse) return { key: api, label: api, disabled: !activeToolApiFilters.has(api), tooltip: 'No rows use this tool' };
    if (allUse)  return { key: api, label: api, disabled: !activeToolApiFilters.has(api), tooltip: 'All rows use this tool' };
    return { key: api, label: api };
  });

  // Termination reason: disable a reason if no row terminated that way.
  // Derived from TERMINATION_BADGE so new badged reasons appear automatically.
  const terminationItems = Object.keys(TERMINATION_BADGE).map(key => {
    const badge = TERMINATION_BADGE[key];
    const hasReason = s => models.some(m => {
      const info = s.models[m];
      if (!info) return false;
      const metrics = (csvData && csvData[s.sample_id] && csvData[s.sample_id][m]) || {};
      return getTerminationReason(info, metrics) === key;
    });
    const anyHas = N > 0 && allData.some(hasReason);
    const label = `${badge.icon} ${badge.label}`;
    if (!anyHas) return { key, label, disabled: !activeTerminationFilters.has(key), tooltip: 'No rows hit this reason' };
    return { key, label };
  });

  // Run-parameter column facets. Eval filter only earns its place with more
  // than one eval loaded; action-model filter whenever the columns span more
  // than one model. Items carry no `disabled` — selecting one always narrows.
  const evalItems = (allEvalNames || []).map(name => ({ key: name, label: name }));
  const actionModelItems = (allActionModels || []).map(name => ({ key: name, label: name }));
  const showEvalFilter = evalItems.length > 1;
  const showActionModelFilter = actionModelItems.length > 1;

  const sortOptions = [
    { value: 'id', label: 'Default order' },
    { value: 'failures', label: 'Most failures' },
    { value: 'divergences', label: 'Divergences' },
    { value: 'toolCalls', label: 'Tool APIs' },
  ];

  // The search box and the one-click filters are in the header
  // (QuickFilters); they still count as active filters here.
  const activeFilterCount =
    (showFailedOnly ? 1 : 0) +
    (showDivergencesOnly ? 1 : 0) +
    (showSplitVotesOnly ? 1 : 0) +
    (searchText.trim() ? 1 : 0) +
    (sortBy !== 'id' ? 1 : 0) +
    activeEvalFilters.size +
    activeActionModelFilters.size +
    activeAutoraterFilters.size +
    activeTaskSettingFilters.size +
    activeTerminationFilters.size +
    activeToolApiFilters.size;

  const hasActiveFilters = activeFilterCount > 0;

  // Pass, fail and error are always listed, as the legend of the card colors;
  // the other outcomes only when there are any.
  const runsNotStarted = notStartedRuns || [];
  const estimates = Object.entries(timeLeft || {});
  const stats = filteredStats || {};
  const outcomeCounts = [
    { key: 'pass', pip: 'pip-pass', label: 'pass', always: true, title: 'Results that pass every verifier' },
    { key: 'fail', pip: 'pip-fail', label: 'fail', always: true, title: 'Results that a verifier failed' },
    { key: 'error', pip: 'pip-error', label: 'error', always: true, title: 'Cases where the run or a verifier failed, so there is no verdict' },
    { key: 'unscored', pip: 'pip-null', label: 'unscored', title: 'Results without verifier verdicts' },
    { key: 'not_finished', pip: 'pip-null', label: 'not finished', title: 'Cases the run has not finished: they have no result file' },
    { key: 'missing', pip: 'pip-null', label: 'missing', title: 'Cases of a run that have no result and are not in its outcome report' },
  ].map(item => ({ ...item, count: stats[item.key] || 0 }))
    .filter(item => item.always || item.count > 0);

  return (
    <div className="sticky-controls" id="sticky-controls">

      <div className="filter-row filter-row-secondary">
        <span className="filter-caption"><Icon name="filter" /> Filters</span>

        {showEvalFilter && (
          <DropdownFilter
            id="eval-filter-dropdown"
            label="Eval"
            items={evalItems}
            activeItems={activeEvalFilters}
            onToggle={toggleEvalFilter}
          />
        )}

        {showActionModelFilter && (
          <DropdownFilter
            id="actionmodel-filter-dropdown"
            label="Action Model"
            items={actionModelItems}
            activeItems={activeActionModelFilters}
            onToggle={toggleActionModelFilter}
          />
        )}

        <DropdownFilter
          id="autorater-filter-dropdown"
          label="Autoraters"
          items={autoraterItems}
          activeItems={activeAutoraterFilters}
          onToggle={toggleAutoraterFilter}
        />

        <DropdownFilter
          id="tasksetting-filter-dropdown"
          label="Task setting"
          items={taskSettingItems}
          activeItems={activeTaskSettingFilters}
          onToggle={toggleTaskSettingFilter}
        />

        <DropdownFilter
          id="termination-filter-dropdown"
          label="Termination"
          items={terminationItems}
          activeItems={activeTerminationFilters}
          onToggle={toggleTerminationFilter}
        />

        <DropdownFilter
          id="toolapi-filter-dropdown"
          label="Tools"
          items={toolApiItems}
          activeItems={activeToolApiFilters}
          onToggle={toggleToolApiFilter}
        />

        <div className="filter-row-divider" />

        {/* The samples listed and, over the visible models, the outcome of
            their results. The swatches are the colors of the sample cards.
            Until the results are loaded there is nothing to count. */}
        <span className="samples-summary" role="status">
          <strong>Samples</strong>
          {N > 0 && (
            <span className="samples-count">
              {filteredData.length.toLocaleString()}
              {filteredData.length !== allData.length && ` / ${allData.length.toLocaleString()}`}
            </span>
          )}
          {N > 0 && outcomeCounts.map(({ key, pip, count, label, title }) => (
            <span key={key} className="samples-outcome" title={title}>
              <i className={`legend-swatch ${pip}`} />{count.toLocaleString()} {label}
            </span>
          ))}
          {runsNotStarted.length > 0 && (
            <span
              className="samples-outcome"
              title={`${runsNotStarted.join(', ')}: no results yet. The tasks of a run are counted once the run starts.`}
            >
              + {runsNotStarted.length} {runsNotStarted.length === 1 ? 'run' : 'runs'} not started
            </span>
          )}
          {/* The time each running evaluation needs for its cases left, as
              the server estimated it at this load. */}
          {estimates.length > 0 && <span className="samples-divider" aria-hidden="true">|</span>}
          {estimates.length > 0 && <strong>Progress</strong>}
          {estimates.map(([run, { seconds, cases, total, started_at: startedAt }]) => (
            <span
              key={run}
              className="samples-outcome"
              title={`${run}: estimated from the evaluation so far, at this load. ${total - cases} of ${total} cases done, ${cases} left in this and its later task settings, each at the time per case of its setting's latest run; a setting that has not started at that of ST for IF and of MT for MTIF. Load the page again to update it.`}
            >
              {estimates.length > 1 && `${run.split('/')[0]}: `}
              {startedAt && `Started ${formatTime(new Date(startedAt))} · `}
              {total > 0 && `${Math.floor((100 * (total - cases)) / total)}% done · `}
              About {formatDuration(seconds)} left in total · Ends around {formatTime(new Date(Date.now() + seconds * 1000))}
            </span>
          ))}
        </span>

        <label className="sort-label">
          Sort:
          <select
            className="sort-select"
            value={sortBy}
            onChange={e => setSortBy(e.target.value)}
          >
            {sortOptions.map(o => (
              <option key={o.value} value={o.value}>{o.label}</option>
            ))}
          </select>
        </label>

        {hasActiveFilters && (
          <button
            className="clear-filters-btn outline secondary"
            onClick={clearAllFilters}
            title="Clear all filters"
          >
            Clear All
            <span className="filter-badge">{activeFilterCount}</span>
          </button>
        )}

      </div>

    </div>
  );
}
