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
import StatsBar from './StatsBar.jsx';
import QuickFilters from './QuickFilters.jsx';
import Icon from './Icon.jsx';
import brandMark from '../assets/multiverse-service-orbit-mark.svg';
import brandMarkInverse from '../assets/multiverse-service-orbit-mark-inverse.svg';

// What the Refresh button says when the pointer rests on it.
function refreshTitle(refreshing, refreshError, loadedAt) {
  if (refreshing) return 'Loading the results again…';
  if (refreshError) return `The results could not be loaded again: ${refreshError}. Click to try again.`;
  if (!loadedAt) return 'Refresh the results';
  const time = loadedAt.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
  return `Refresh the results (loaded at ${time})`;
}

export default function Header({ evalName, evalNames, modelsMeta, evalsMeta, notStartedRuns, timeLeft, allData, csvData, visibleModels, toggleModel, quickFilters, fullscreen, onToggleFullscreen, onAnalyticsClick, onHome, onRefresh, refreshing, refreshError, loadedAt, theme, onToggleTheme }) {
  // The brand is a link to the page itself. A plain click returns to the
  // sample list without loading the data again; a click that opens a new tab
  // or window is left to the browser.
  function handleHomeClick(e) {
    if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    e.preventDefault();
    onHome();
  }

  return (
    <header className="workspace-header">
      <div className="header-controls">
        {/* Three columns: the name of the page over the search box and the
            one-click filters, the model cards, and the buttons in a stack. */}
        <div className="header-lead">
          {/* Beside the name of the page: the button that loads the results
              again, for an evaluation that is still running. */}
          <div className="brand-row">
            <a className="workspace-brand" href="/" onClick={handleHomeClick} title="Back to the sample list">
              <img className="brand-mark" src={theme === 'dark' ? brandMarkInverse : brandMark} width="38" height="38" alt="" aria-hidden="true" draggable={false} />
              <div><div className="brand-name">MultiVerse</div><h1>Result explorer</h1></div>
            </a>
            <button
              className={`refresh-btn outline secondary${refreshing ? ' refreshing' : ''}${refreshError ? ' failed' : ''}`}
              onClick={onRefresh}
              disabled={refreshing}
              aria-label="Refresh the results"
              title={refreshTitle(refreshing, refreshError, loadedAt)}
            >
              <Icon name="refresh" />
            </button>
          </div>
          <QuickFilters {...quickFilters} />
        </div>
        {/* One card per model and evaluation run; the card names its run. */}
        <section className="model-overview" id="global-stats" aria-label="Model performance">
          <StatsBar
            evalName={evalName}
            evalNames={evalNames}
            modelsMeta={modelsMeta}
            evalsMeta={evalsMeta}
            notStartedRuns={notStartedRuns}
            timeLeft={timeLeft}
            allData={allData}
            csvData={csvData}
            visibleModels={visibleModels}
            toggleModel={toggleModel}
          />
        </section>
        <div className="header-actions">
          <button
            className="theme-toggle outline secondary"
            onClick={onToggleTheme}
            aria-label={`Switch to ${theme === 'dark' ? 'light' : 'dark'} theme`}
            title={`Switch to ${theme === 'dark' ? 'light' : 'dark'} theme`}
          >
            <Icon name={theme === 'dark' ? 'sun' : 'moon'} />
            <span>{theme === 'dark' ? 'Light' : 'Dark'}</span>
          </button>
          <button
            className={`fullscreen-btn outline secondary${fullscreen ? ' active' : ''}`}
            onClick={onToggleFullscreen}
            title={fullscreen ? 'Show filters' : 'Hide filters for more reading space'}
            aria-pressed={fullscreen}
          >
            <Icon name={fullscreen ? 'filter' : 'expand'} />
            <span>{fullscreen ? 'Show filters' : 'Focus view'}</span>
          </button>
          <button className="analytics-btn" onClick={onAnalyticsClick} aria-label="Analytics" title="Analytics">
            <Icon name="chart" /> <span>Analytics</span>
          </button>
        </div>
      </div>
    </header>
  );
}
