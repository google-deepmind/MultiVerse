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
import Icon from './Icon.jsx';
import brandMark from '../assets/multiverse-service-orbit-mark.svg';
import brandMarkInverse from '../assets/multiverse-service-orbit-mark-inverse.svg';

export default function Header({ evalName, evalNames, modelsMeta, evalsMeta, allData, csvData, visibleModels, toggleModel, fullscreen, onToggleFullscreen, onAnalyticsClick, theme, onToggleTheme }) {
  return (
    <header className="workspace-header">
      <div className="header-controls">
        <div className="workspace-brand">
          <img className="brand-mark" src={theme === 'dark' ? brandMarkInverse : brandMark} width="38" height="38" alt="" aria-hidden="true" draggable={false} />
          <div><div className="brand-name">MultiVerse</div><h1>Result explorer</h1></div>
        </div>
        <div className="workspace-context" title={evalName}>
          <span className="context-label">{evalNames.length > 1 ? `${evalNames.length} evaluation runs` : 'Evaluation run'}</span>
          <span className="context-value">{evalName || 'Loading evaluation…'}</span>
        </div>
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
      <section className="model-overview" aria-label="Model overview">
        <div className="section-caption"><span>Model performance</span><span>Click a model to show or hide its results</span></div>
        <div id="global-stats">
          <StatsBar
            evalName={evalName}
            evalNames={evalNames}
            modelsMeta={modelsMeta}
            evalsMeta={evalsMeta}
            allData={allData}
            csvData={csvData}
            visibleModels={visibleModels}
            toggleModel={toggleModel}
          />
        </div>
      </section>
    </header>
  );
}
