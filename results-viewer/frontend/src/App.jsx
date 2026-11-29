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

import React, { useState, useEffect, useLayoutEffect, useRef } from 'react';
import { useEvalData } from './hooks/useEvalData.js';
import { useFilters } from './hooks/useFilters.js';
import { useTheme } from './hooks/useTheme.js';
import { API_BASE } from './constants.js';
import Header from './components/Header.jsx';
import StickyControls from './components/StickyControls.jsx';
import SampleList from './components/SampleList.jsx';
import DetailPane from './components/DetailPane.jsx';
import AnalyticsModal from './components/AnalyticsModal.jsx';

export default function App() {
  const [theme, toggleTheme] = useTheme();
  const { allData, setAllData, csvData, evalName, evalNames, modelsMeta, evalsMeta, defaultVerifierModel, notStartedRuns, timeLeft, loading, error, refresh, refreshing, refreshError, loadedAt, dataVersion } = useEvalData();
  const {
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
  } = useFilters(allData, csvData, modelsMeta, evalNames);

  const [analyticsOpen, setAnalyticsOpen] = useState(false);
  const [fullscreen, setFullscreen] = useState(false);
  const [selectedSampleId, setSelectedSampleId] = useState(null);
  const listRef = useRef(null);

  // Scrollbar width sync (measured on the list panel)
  useEffect(() => {
    function syncScrollbarWidth() {
      const list = listRef.current;
      if (!list) return;
      const w = list.offsetWidth - list.clientWidth;
      document.documentElement.style.setProperty('--scrollbar-width', w + 'px');
    }
    syncScrollbarWidth();
    if (!listRef.current) return;
    const observer = new ResizeObserver(syncScrollbarWidth);
    observer.observe(listRef.current);
    return () => observer.disconnect();
  }, [loading]);

  // Close detail pane if the selected sample is filtered out
  useEffect(() => {
    if (selectedSampleId && !filteredData.find(s => s.sample_id === selectedSampleId)) {
      setSelectedSampleId(null);
    }
  }, [filteredData, selectedSampleId]);

  function handleSelect(sampleId) {
    setSelectedSampleId(prev => prev === sampleId ? null : sampleId);
  }

  // Keep the open sample in view in the list. Opening a sample turns the grid
  // of cards into a narrow list, and closing it turns the list back into the
  // grid; either way every card moves, so the list is scrolled to put the
  // card of that sample in the middle. Choosing another card of the narrow
  // list scrolls only when that card is not fully in view.
  const lastSelectedRef = useRef(null);
  const keepScrollRef = useRef(false);
  useLayoutEffect(() => {
    const previous = lastSelectedRef.current;
    lastSelectedRef.current = selectedSampleId;
    if (keepScrollRef.current) {
      keepScrollRef.current = false;
      return;
    }
    const list = listRef.current;
    const target = selectedSampleId || previous;
    const row = target ? document.getElementById(`row-${target}`) : null;
    if (!list || !row) return;
    const listRect = list.getBoundingClientRect();
    const rowRect = row.getBoundingClientRect();
    const layoutChanged = !selectedSampleId || !previous;
    const inView = rowRect.top >= listRect.top && rowRect.bottom <= listRect.bottom;
    if (!layoutChanged && inView) return;
    list.scrollTop += rowRect.top - listRect.top - Math.max(0, (list.clientHeight - rowRect.height) / 2);
  }, [selectedSampleId]);

  // The first screen: the sample list from its top, with no sample open. The
  // filters are kept, as they are when the page is loaded again.
  function handleHome() {
    // The list goes to its top, not to the sample that was open.
    if (selectedSampleId) keepScrollRef.current = true;
    setSelectedSampleId(null);
    setAnalyticsOpen(false);
    setFullscreen(false);
    if (listRef.current) listRef.current.scrollTop = 0;
  }

  const hasDetail = !!selectedSampleId;

  // verifier_model is the rater the host-side scorer used. Columns scored by
  // different raters are labelled with their judge. One judge for every
  // column is named only when it is not the default of `multiverse eval`.
  const allEvaluatorModels = new Set();
  if (csvData) {
    Object.values(csvData).forEach(perModel => {
      Object.values(perModel).forEach(metrics => {
        const em = metrics?.verifier_model;
        if (em && em !== 'None' && em !== '') allEvaluatorModels.add(em);
      });
    });
  }
  const hasMixedEvaluators = allEvaluatorModels.size > 1;
  const soleEvaluator = allEvaluatorModels.size === 1 ? [...allEvaluatorModels][0] : null;
  const showEvaluators = hasMixedEvaluators || (soleEvaluator !== null && soleEvaluator !== defaultVerifierModel);

  return (
    <div className={`app-container${fullscreen ? ' fullscreen' : ''}${hasDetail ? ' inspecting' : ''}`}>
      <Header
        evalName={evalName}
        evalNames={evalNames}
        modelsMeta={modelsMeta}
        evalsMeta={evalsMeta}
        notStartedRuns={notStartedRuns}
        allData={allData}
        csvData={csvData}
        visibleModels={effectiveVisibleModels}
        toggleModel={toggleModel}
        quickFilters={{
          searchText,
          setSearchText,
          showDivergencesOnly,
          showFailedOnly,
          showSplitVotesOnly,
          setShowDivergencesOnly,
          setShowFailedOnly,
          setShowSplitVotesOnly,
        }}
        fullscreen={fullscreen}
        onToggleFullscreen={() => setFullscreen(f => !f)}
        onAnalyticsClick={() => setAnalyticsOpen(true)}
        onHome={handleHome}
        onRefresh={refresh}
        refreshing={refreshing}
        refreshError={refreshError}
        loadedAt={loadedAt}
        theme={theme}
        onToggleTheme={toggleTheme}
      />
      {showEvaluators && (
        <div className={hasMixedEvaluators ? 'mixed-evaluator-warning' : 'evaluator-info'}>
          {hasMixedEvaluators
            ? `⚠ Mixed verifier models: ${[...allEvaluatorModels].join(', ')}. Their verdicts may not be directly comparable.`
            : `Verifier model: ${soleEvaluator}`}
        </div>
      )}
      <StickyControls
        showFailedOnly={showFailedOnly}
        showDivergencesOnly={showDivergencesOnly}
        showSplitVotesOnly={showSplitVotesOnly}
        activeEvalFilters={activeEvalFilters}
        activeActionModelFilters={activeActionModelFilters}
        activeAutoraterFilters={activeAutoraterFilters}
        activeToolApiFilters={activeToolApiFilters}
        activeTaskSettingFilters={activeTaskSettingFilters}
        activeTerminationFilters={activeTerminationFilters}
        toggleEvalFilter={toggleEvalFilter}
        toggleActionModelFilter={toggleActionModelFilter}
        toggleAutoraterFilter={toggleAutoraterFilter}
        toggleToolApiFilter={toggleToolApiFilter}
        toggleTaskSettingFilter={toggleTaskSettingFilter}
        toggleTerminationFilter={toggleTerminationFilter}
        allToolApis={allToolApis}
        allEvalNames={allEvalNames}
        allActionModels={allActionModels}
        filteredData={filteredData}
        filteredStats={filteredStats}
        notStartedRuns={notStartedRuns}
        timeLeft={timeLeft}
        allData={allData}
        csvData={csvData}
        visibleModels={effectiveVisibleModels}
        searchText={searchText}
        sortBy={sortBy}
        setSortBy={setSortBy}
        clearAllFilters={clearAllFilters}
      />
      <AnalyticsModal
        theme={theme}
        isOpen={analyticsOpen}
        onClose={() => setAnalyticsOpen(false)}
        visibleModels={effectiveVisibleModels}
        allData={allData}
        filteredData={filteredData}
        modelsMeta={modelsMeta}
        onSelectSample={sampleId => {
          clearAllFilters();
          setSelectedSampleId(sampleId);
          setAnalyticsOpen(false);
        }}
        csvData={csvData}
      />
      <main id="sample-list" className={hasDetail ? 'has-detail' : ''}>
        <div className={`list-panel${hasDetail ? '' : ' grid-layout'}`} ref={listRef}>
          {loading ? (
            <div className="viewer-state" role="status" aria-busy="true"><strong>Loading evaluation results</strong><p>Preparing samples and model scores…</p></div>
          ) : error ? (
            <article className="viewer-state viewer-state-error" role="alert"><strong>Unable to load results</strong><p>{error}</p><button onClick={() => window.location.reload()}>Try again</button></article>
          ) : (
            <SampleList
              filteredData={filteredData}
              visibleModels={effectiveVisibleModels}
              csvData={csvData}
              modelsMeta={modelsMeta}
              selectedId={selectedSampleId}
              onSelect={handleSelect}
            />
          )}
        </div>
        {hasDetail && (
          <DetailPane
            sampleId={selectedSampleId}
            dataVersion={dataVersion}
            allData={allData}
            setAllData={setAllData}
            csvData={csvData}
            visibleModels={effectiveVisibleModels}
            modelsMeta={modelsMeta}
            evalNames={evalNames}
            onClose={() => setSelectedSampleId(null)}
            hasMixedEvaluators={hasMixedEvaluators}
          />
        )}
      </main>
    </div>
  );
}
