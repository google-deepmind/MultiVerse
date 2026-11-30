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

import React, { useState, useRef, useEffect, useCallback } from 'react';
import { getCellOutcome, getEvalColor, orderModelKeys, runCoversTask } from '../utils.js';
import { VERIFIERS } from '../constants.js';
import RunParamsPopup from './RunParamsPopup.jsx';

export default function StatsBar({ evalName, evalNames, modelsMeta, evalsMeta, notStartedRuns, allData, csvData, visibleModels, toggleModel }) {
  const [runParams, setRunParams] = useState(null);

  // Chevron scroll affordance: show an edge button only when the card row has
  // more content in that direction. Recomputed on scroll, on resize, and when
  // the data (card count) changes.
  const scrollRef = useRef(null);
  const [canLeft, setCanLeft] = useState(false);
  const [canRight, setCanRight] = useState(false);

  const updateScrollHints = useCallback(() => {
    const el = scrollRef.current;
    if (!el) return;
    // The first card snaps to the row's 2px padding, which is not a scroll.
    setCanLeft(el.scrollLeft > 4);
    setCanRight(el.scrollLeft < el.scrollWidth - el.clientWidth - 1);
  }, []);

  useEffect(() => {
    const el = scrollRef.current;
    if (!el) return;
    updateScrollHints();
    el.addEventListener('scroll', updateScrollHints, { passive: true });
    const ro = new ResizeObserver(updateScrollHints);
    ro.observe(el);
    return () => {
      el.removeEventListener('scroll', updateScrollHints);
      ro.disconnect();
    };
  }, [updateScrollHints, allData]);

  function scrollByDir(dir) {
    const el = scrollRef.current;
    if (!el) return;
    el.scrollBy({ left: dir * Math.max(160, el.clientWidth * 0.8), behavior: 'smooth' });
  }

  if (!allData || allData.length === 0) return null;

  const evals = evalNames && evalNames.length ? evalNames : [];

  const seenModels = new Set();
  allData.forEach(s => Object.keys(s.models).forEach(m => seenModels.add(m)));
  // Order cards by command-line (evalNames) order, matching the columns.
  const allModels = orderModelKeys(seenModels, modelsMeta, evals);

  function openRunParams(e, ev) {
    e.stopPropagation();
    const rect = e.currentTarget.getBoundingClientRect();
    setRunParams({
      evalName: ev,
      color: getEvalColor(ev, evals),
      meta: (evalsMeta || {})[ev] || null,
      position: { top: rect.bottom + 6, left: rect.left },
    });
  }

  return (
    <div className="stats-flex-wrap">
      {canLeft && (
        <button
          className="stats-scroll-btn stats-scroll-btn--left"
          onClick={() => scrollByDir(-1)}
          aria-label="Scroll cards left"
        >
          ‹
        </button>
      )}
      <div className="stats-flex" ref={scrollRef}>
        {allModels.map(m => {
        const isVisible = visibleModels.has(m);
        const meta = (modelsMeta || {})[m] || {};
        const displayName = meta.model_name || m;
        const evName = meta.eval_name;
        const evColor = evName ? getEvalColor(evName, evals) : null;

        const counts = { pass: 0, fail: 0, error: 0, unscored: 0, not_finished: 0, missing: 0 };
        let runStillGoing = true;
        let total = 0;
        const verifierPassCounts = Object.fromEntries(VERIFIERS.map(({ key }) => [key, 0]));

        allData.forEach(s => {
          if (!s.models[m] && !runCoversTask(s, evName)) return;
          const outcome = getCellOutcome(s, m, csvData);
          total++;
          counts[outcome]++;
          if (outcome === 'not_finished' && s.models[m].not_run !== 'evaluation_in_progress') runStillGoing = false;
          if (outcome !== 'pass' && outcome !== 'fail') return;

          const metrics = (csvData[s.sample_id] && csvData[s.sample_id][m]) || {};
          VERIFIERS.forEach(({ key, metric }) => {
            if (metrics[metric] === true) verifierPassCounts[key]++;
          });
        });

        const evaluated = counts.pass + counts.fail;
        const passPct = evaluated > 0 ? ((counts.pass / evaluated) * 100).toFixed(1) : '0.0';

        return (
          <div key={m} className="stats-model-card-wrap">
          <button
            type="button"
            className={`stats-model-card${isVisible ? '' : ' stats-model-card--hidden'}`}
            onClick={() => toggleModel(m)}
            title={isVisible ? `Hide ${displayName}` : `Show ${displayName}`}
            aria-pressed={isVisible}
            aria-label={`${displayName}: ${counts.pass} of ${evaluated} scored cases passed. ${isVisible ? 'Hide' : 'Show'} results`}
          >
            {/* The card is the one place that names the evaluation run. */}
            {evName && (
              <div className="stats-model-eval-row">
                <span className="eval-badge" style={{ background: evColor }} title={`From eval: ${evName}`}>
                  {evName}
                </span>
              </div>
            )}
            <div className="stats-model-name">{displayName}</div>
            <div className="stats-model-pass">
              <span className="stats-rate">{evaluated > 0 ? passPct : '—'}{evaluated > 0 && <span>%</span>}</span>
              <span className="stats-fraction">{counts.pass} / {evaluated} passed</span>
            </div>
            <div className="stats-progress" aria-hidden="true"><span style={{ width: `${passPct}%` }} /></div>
            {counts.error > 0 && (
              <div className="stats-model-skipped">
                Errors: {counts.error}/{total}
              </div>
            )}
            {counts.unscored > 0 && <div className="stats-model-not-run">Unscored: {counts.unscored}/{total}</div>}
            {counts.missing > 0 && <div className="stats-model-not-run">Missing: {counts.missing}/{total}</div>}
            {counts.not_finished > 0 && (
              <div
                className="stats-model-not-run"
                title={runStillGoing
                  ? 'Cases the run has not finished: its outcome report lists them as in progress, and they have no result file yet.'
                  : 'Cases without a result file: the run was interrupted before it finished them.'}
              >
                Not finished: {counts.not_finished}/{total}
              </div>
            )}
            <div className="stats-model-details">
              <span className="stats-verifier-scope">Passes on scored cases</span>
              {VERIFIERS.map(({ key, label }) => (
                <span key={key} title={`${label} passes on scored cases`}>{label} <b>{verifierPassCounts[key]}</b></span>
              ))}
            </div>
          </button>
          {evName && (
            <button
              type="button"
              className="run-params-btn"
              title="View run parameters"
              aria-label={`View run parameters for ${evName}`}
              onClick={e => openRunParams(e, evName)}
            >
              <span aria-hidden="true">ℹ️</span>
            </button>
          )}
          </div>
        );
        })}
        {/* A run named on the command line that has no results yet: an empty
            card in its place, filled when the run starts. */}
        {(notStartedRuns || []).map(ev => (
          <div key={ev} className="stats-model-card-wrap">
            <div
              className="stats-model-card stats-model-card--not-started"
              title="This run has no results folder yet. It is loaded when the run starts: load the page again to see it."
            >
              <div className="stats-model-eval-row">
                <span className="eval-badge" style={{ background: getEvalColor(ev, evals) }} title={`Run: ${ev}`}>
                  {ev}
                </span>
              </div>
              <div className="stats-model-name">Not started</div>
              <div className="stats-not-started-note">No results yet</div>
            </div>
          </div>
        ))}
      </div>
      {canRight && (
        <button
          className="stats-scroll-btn stats-scroll-btn--right"
          onClick={() => scrollByDir(1)}
          aria-label="Scroll cards right"
        >
          ›
        </button>
      )}
      {runParams && (
        <RunParamsPopup
          evalName={runParams.evalName}
          color={runParams.color}
          meta={runParams.meta}
          position={runParams.position}
          onClose={() => setRunParams(null)}
        />
      )}
    </div>
  );
}
