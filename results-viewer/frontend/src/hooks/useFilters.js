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

import { useState, useMemo, useEffect } from 'react';
import { AUTORATER_METRIC_MAP, TERMINATION_BADGE, getTerminationReason } from '../constants.js';
import { getSampleModelStatus, orderModelKeys, hasSplitVotes, columnsOfTask, countOutcomes } from '../utils.js';

const LS_KEY = 'multiverse-filters-v1';
// The orders of the sample list that the Sort menu offers.
const SORT_ORDERS = ['id', 'failures', 'divergences'];

export const TASK_SETTINGS = [
  { key: 'ST', description: 'Single-turn' },
  { key: 'IF', description: 'Single-turn with instructions' },
  { key: 'MT', description: 'Multi-turn' },
  { key: 'MTIF', description: 'Multi-turn with instructions' },
];

export function getTaskSetting(sample) {
  if (sample.is_multiturn) return sample.has_instructions ? 'MTIF' : 'MT';
  return sample.has_instructions ? 'IF' : 'ST';
}

const TASK_SETTING_RANK = Object.fromEntries(TASK_SETTINGS.map(({ key }, rank) => [key, rank]));

// The default order: the samples of each task setting together, in the order
// of TASK_SETTINGS, and within a setting in the order they were loaded (by ID).
function inTaskSettingOrder(samples) {
  return [...samples].sort((a, b) => TASK_SETTING_RANK[getTaskSetting(a)] - TASK_SETTING_RANK[getTaskSetting(b)]);
}

function restoreTaskSettings(saved) {
  if (!Array.isArray(saved?.activeTaskSettingFilters)) return [];
  return saved.activeTaskSettingFilters.filter(key => TASK_SETTINGS.some(setting => setting.key === key));
}

function loadFromLS() {
  try {
    const raw = localStorage.getItem(LS_KEY);
    if (!raw) return null;
    return JSON.parse(raw);
  } catch { return null; }
}

function saveToLS(state) {
  try {
    localStorage.setItem(LS_KEY, JSON.stringify(state));
  } catch {}
}

export function useFilters(allData, csvData, modelsMeta, evalNames) {
  const saved = useMemo(() => loadFromLS(), []);

  const [visibleModels, setVisibleModels] = useState(new Set());
  // Column-restriction facets over run parameters. Empty = no restriction
  // (show all). Selecting values narrows the visible columns to those whose
  // eval / action model is selected, intersected with per-card visibility.
  const [activeEvalFilters, setActiveEvalFilters] = useState(
    () => new Set(saved?.activeEvalFilters || [])
  );
  const [activeActionModelFilters, setActiveActionModelFilters] = useState(
    () => new Set(saved?.activeActionModelFilters || [])
  );
  const [activeAutoraterFilters, setActiveAutoraterFilters] = useState(
    () => new Set((saved?.activeAutoraterFilters || []).filter(key => Object.hasOwn(AUTORATER_METRIC_MAP, key)))
  );
  const [activeToolApiFilters, setActiveToolApiFilters] = useState(
    () => new Set(saved?.activeToolApiFilters || [])
  );
  const [activeTaskSettingFilters, setActiveTaskSettingFilters] = useState(
    () => new Set(restoreTaskSettings(saved))
  );
  const [activeTerminationFilters, setActiveTerminationFilters] = useState(
    () => new Set((saved?.activeTerminationFilters || []).filter(key => Object.hasOwn(TERMINATION_BADGE, key)))
  );
  const [showFailedOnly, setShowFailedOnly] = useState(saved?.showFailedOnly ?? false);
  const [showDivergencesOnly, setShowDivergencesOnly] = useState(saved?.showDivergencesOnly ?? false);
  const [showSplitVotesOnly, setShowSplitVotesOnly] = useState(saved?.showSplitVotesOnly ?? false);
  const [searchText, setSearchText] = useState(saved?.searchText ?? '');
  // A saved order that the page no longer offers falls back to the default.
  const [sortBy, setSortBy] = useState(SORT_ORDERS.includes(saved?.sortBy) ? saved.sortBy : 'id');

  // When data loads, init visibleModels
  useEffect(() => {
    if (allData.length === 0) return;
    const models = new Set();
    allData.forEach(s => Object.keys(s.models).forEach(m => models.add(m)));
    setVisibleModels(models);
  }, [allData]);

  // Persist filter state to localStorage
  useEffect(() => {
    saveToLS({
      activeEvalFilters: Array.from(activeEvalFilters),
      activeActionModelFilters: Array.from(activeActionModelFilters),
      activeAutoraterFilters: Array.from(activeAutoraterFilters),
      activeToolApiFilters: Array.from(activeToolApiFilters),
      activeTaskSettingFilters: Array.from(activeTaskSettingFilters),
      activeTerminationFilters: Array.from(activeTerminationFilters),
      showFailedOnly,
      showDivergencesOnly,
      showSplitVotesOnly,
      searchText,
      sortBy,
    });
  }, [activeEvalFilters, activeActionModelFilters, activeAutoraterFilters, activeToolApiFilters, activeTaskSettingFilters, activeTerminationFilters, showFailedOnly, showDivergencesOnly, showSplitVotesOnly, searchText, sortBy]);

  const allModels = useMemo(() => {
    const models = new Set();
    allData.forEach(s => Object.keys(s.models).forEach(m => models.add(m)));
    return orderModelKeys(models, modelsMeta, evalNames);
  }, [allData, modelsMeta, evalNames]);

  // Distinct facet values across all columns, for the run-parameter filters.
  const allEvalNames = useMemo(() => {
    const out = [];
    Object.values(modelsMeta || {}).forEach(m => {
      if (m && !out.includes(m.eval_name)) out.push(m.eval_name);
    });
    return out;
  }, [modelsMeta]);

  const allActionModels = useMemo(() => {
    const out = [];
    Object.values(modelsMeta || {}).forEach(m => {
      if (m && !out.includes(m.model_name)) out.push(m.model_name);
    });
    return out.sort();
  }, [modelsMeta]);

  // Per-card visibility intersected with the run-parameter restrictions. This
  // is what the sample list, columns, and stats actually render.
  const effectiveVisibleModels = useMemo(() => {
    const out = new Set();
    // Iterate in command-line (evalNames) order so columns render in the order
    // the evals were passed, regardless of toggle history or sample coverage.
    orderModelKeys(visibleModels, modelsMeta, evalNames).forEach(k => {
      const meta = (modelsMeta || {})[k] || {};
      if (activeEvalFilters.size > 0 && !activeEvalFilters.has(meta.eval_name)) return;
      if (activeActionModelFilters.size > 0 && !activeActionModelFilters.has(meta.model_name)) return;
      out.add(k);
    });
    return out;
  }, [visibleModels, modelsMeta, evalNames, activeEvalFilters, activeActionModelFilters]);

  const allToolApis = useMemo(() => {
    const toolApis = new Set();
    allData.forEach(s => (s.tool_apis || []).forEach(api => toolApis.add(api)));
    return Array.from(toolApis).sort();
  }, [allData]);

  const filteredData = useMemo(() => {
    let filtered = allData;

    // A task is listed when a visible column has, or owes, a result for it.
    // Hiding the model of a run, or filtering by run, removes the tasks that
    // only that run includes.
    if (effectiveVisibleModels.size > 0) {
      filtered = filtered.filter(s => columnsOfTask(s, effectiveVisibleModels, modelsMeta).length > 0);
    }

    // Free-text search on query or sample id
    if (searchText.trim()) {
      const q = searchText.trim().toLowerCase();
      filtered = filtered.filter(s =>
        (s.query || '').toLowerCase().includes(q) ||
        String(s.sample_id || '').toLowerCase().includes(q)
      );
    }

    if (showFailedOnly) {
      filtered = filtered.filter(s =>
        Array.from(effectiveVisibleModels).some(m => {
          const status = getSampleModelStatus(s, m, csvData);
          return status === 'fail' || status === 'skipped';
        })
      );
    }

    if (activeAutoraterFilters.size > 0) {
      filtered = filtered.filter(s =>
        Array.from(effectiveVisibleModels).some(m => {
          const info = s.models[m];
          if (!info) return false;
          const metrics = (csvData[s.sample_id] && csvData[s.sample_id][m]) || {};
          if (metrics['skipped'] === true || info.skipped) return false;
          return Array.from(activeAutoraterFilters).some(key => {
            const field = AUTORATER_METRIC_MAP[key];
            const val = metrics[field];
            return val === false;
          });
        })
      );
    }

    if (activeToolApiFilters.size > 0) {
      filtered = filtered.filter(s => {
        const sampleApis = new Set(s.tool_apis || []);
        return Array.from(activeToolApiFilters).some(api => sampleApis.has(api));
      });
    }

    if (activeTaskSettingFilters.size > 0) {
      filtered = filtered.filter(s => activeTaskSettingFilters.has(getTaskSetting(s)));
    }

    if (activeTerminationFilters.size > 0) {
      filtered = filtered.filter(s =>
        Array.from(effectiveVisibleModels).some(m => {
          const info = s.models[m];
          if (!info) return false;
          const metrics = (csvData[s.sample_id] && csvData[s.sample_id][m]) || {};
          const term = getTerminationReason(info, metrics);
          return term && activeTerminationFilters.has(term);
        })
      );
    }

    if (showDivergencesOnly) {
      filtered = filtered.filter(s => {
        const statuses = Array.from(effectiveVisibleModels)
          .map(m => getSampleModelStatus(s, m, csvData))
          .filter(st => st !== null && st !== 'skipped');
        return statuses.includes('pass') && statuses.includes('fail');
      });
    }

    if (showSplitVotesOnly) {
      // Samples where any visible model has a non-unanimous verifier vote on
      // any dimension — the flaky-verdict rows worth human inspection.
      filtered = filtered.filter(s =>
        Array.from(effectiveVisibleModels).some(m => {
          if (!s.models[m]) return false;
          const metrics = (csvData[s.sample_id] && csvData[s.sample_id][m]) || {};
          return hasSplitVotes(metrics);
        })
      );
    }

    // Sort
    if (sortBy === 'failures') {
      filtered = [...filtered].sort((a, b) => {
        const failsA = Array.from(effectiveVisibleModels).filter(m => getSampleModelStatus(a, m, csvData) === 'fail').length;
        const failsB = Array.from(effectiveVisibleModels).filter(m => getSampleModelStatus(b, m, csvData) === 'fail').length;
        return failsB - failsA;
      });
    } else if (sortBy === 'divergences') {
      filtered = [...filtered].sort((a, b) => {
        function divergenceScore(s) {
          const statuses = Array.from(effectiveVisibleModels)
            .map(m => getSampleModelStatus(s, m, csvData))
            .filter(st => st !== null && st !== 'skipped');
          const passes = statuses.filter(st => st === 'pass').length;
          const fails = statuses.filter(st => st === 'fail').length;
          const total = passes + fails;
          if (total === 0) return 0;
          // Highest divergence when passes ≈ fails
          return Math.min(passes, fails);
        }
        return divergenceScore(b) - divergenceScore(a);
      });
    } else {
      filtered = inTaskSettingOrder(filtered);
    }

    return filtered;
  }, [allData, csvData, modelsMeta, effectiveVisibleModels, activeAutoraterFilters, activeToolApiFilters, activeTaskSettingFilters, activeTerminationFilters, showFailedOnly, showDivergencesOnly, showSplitVotesOnly, searchText, sortBy]);

  // The outcomes of the listed samples, named as on the sample cards.
  const filteredStats = useMemo(
    () => countOutcomes(filteredData, effectiveVisibleModels, modelsMeta, csvData),
    [filteredData, effectiveVisibleModels, modelsMeta, csvData]
  );

  function toggleModel(model) {
    setVisibleModels(prev => {
      const next = new Set(prev);
      if (next.has(model)) next.delete(model);
      else next.add(model);
      return next;
    });
  }

  function toggleEvalFilter(name) {
    setActiveEvalFilters(prev => {
      const next = new Set(prev);
      if (next.has(name)) next.delete(name);
      else next.add(name);
      return next;
    });
  }

  function toggleActionModelFilter(name) {
    setActiveActionModelFilters(prev => {
      const next = new Set(prev);
      if (next.has(name)) next.delete(name);
      else next.add(name);
      return next;
    });
  }

  function toggleAutoraterFilter(key) {
    setActiveAutoraterFilters(prev => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  }

  function toggleToolApiFilter(api) {
    setActiveToolApiFilters(prev => {
      const next = new Set(prev);
      if (next.has(api)) next.delete(api);
      else next.add(api);
      return next;
    });
  }

  function toggleTaskSettingFilter(key) {
    setActiveTaskSettingFilters(prev => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  }

  function toggleTerminationFilter(key) {
    setActiveTerminationFilters(prev => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  }

  function clearAllFilters() {
    setShowFailedOnly(false);
    setShowDivergencesOnly(false);
    setShowSplitVotesOnly(false);
    setActiveEvalFilters(new Set());
    setActiveActionModelFilters(new Set());
    setActiveAutoraterFilters(new Set());
    setActiveToolApiFilters(new Set());
    setActiveTaskSettingFilters(new Set());
    setActiveTerminationFilters(new Set());
    setSearchText('');
    setSortBy('id');
  }

  return {
    visibleModels,
    effectiveVisibleModels,
    activeEvalFilters,
    activeActionModelFilters,
    activeAutoraterFilters,
    activeToolApiFilters,
    activeTaskSettingFilters,
    activeTerminationFilters,
    showFailedOnly,
    showDivergencesOnly,
    showSplitVotesOnly,
    setShowFailedOnly,
    setShowDivergencesOnly,
    setShowSplitVotesOnly,
    searchText,
    setSearchText,
    sortBy,
    setSortBy,
    clearAllFilters,
    toggleModel,
    toggleEvalFilter,
    toggleActionModelFilter,
    toggleAutoraterFilter,
    toggleToolApiFilter,
    toggleTaskSettingFilter,
    toggleTerminationFilter,
    filteredData,
    filteredStats,
    allModels,
    allToolApis,
    allEvalNames,
    allActionModels,
  };
}
