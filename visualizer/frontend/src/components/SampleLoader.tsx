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

import { useState } from 'react';
import multiverseLockupInverse from '../../../branding/multiverse-service-orbit-lockup-inverse.svg';
import multiverseLockup from '../../../branding/multiverse-service-orbit-lockup.svg';
import type { DatasetInfo, SampleSummary } from '../types';
import ThemeToggle, { type Theme } from './ThemeToggle';

export default function SampleLoader({
  theme = 'dark', onToggleTheme, samples, onLoaded, readOnly = false, dataset,
}: {
  theme?: Theme;
  onToggleTheme?: () => void;
  samples: SampleSummary[];
  onLoaded: (s: SampleSummary) => void;
  readOnly?: boolean;
  dataset?: DatasetInfo;
}) {
  const [search, setSearch] = useState('');
  const [setting, setSetting] = useState('all');

  const settings = [...new Set(samples.map((s) => s.dataset?.setting).filter(
    (value): value is string => Boolean(value),
  ))].sort((a, b) => {
    const order = ['ST', 'IF', 'MT', 'MTIF'];
    return order.indexOf(a) - order.indexOf(b) || a.localeCompare(b);
  });
  const query = search.trim().toLowerCase();
  const visible = samples.filter((s) =>
    (setting === 'all' || s.dataset?.setting === setting)
    && (!query || [s.id, s.task_name, s.query, ...s.services].join(' ').toLowerCase().includes(query)),
  );

  return (
    <section className={`screen loader-screen${dataset ? ' catalog-loader' : ''}`}>
      {/* Inside the scrolling screen, so its right gap starts at the scrollbar. */}
      {onToggleTheme && <ThemeToggle theme={theme} onToggle={onToggleTheme} className="floating" />}
      <div className="loader-hero">
        <img className="loader-logo" src={theme === 'dark' ? multiverseLockupInverse : multiverseLockup}
          alt="MultiVerse" width="208" height="56" />
        <h1>Task Visualizer</h1>
        <p>Inspect golden trajectories and explore environment state.</p>
        {readOnly && <span className="read-only-label">Read-only</span>}
      </div>
      {dataset && <div className="dataset-provenance">
        <a href={dataset.source_url} target="_blank" rel="noreferrer">{dataset.repo_id}</a>
        <strong>{dataset.revision} · {dataset.split}</strong>
        <span>{dataset.task_count} release tasks</span>
        <div className="dataset-counts">
          {Object.entries(dataset.counts).map(([name, count]) => <span key={name}>{name}: {count}</span>)}
        </div>
        <details>
          <summary>Dataset revision</summary>
          <code>{dataset.resolved_revision}</code>
        </details>
      </div>}
      {(samples.length > 0 || dataset) && (
        <div className="recents">
          <h3>{dataset ? `${dataset.split === 'validation' ? 'Validation' : dataset.split} tasks` : 'Recent samples'}</h3>
          {dataset && <>
            <div className="dataset-filters">
              <input type="search" aria-label="Search tasks" placeholder="Search tasks, IDs, or services"
                value={search} onChange={(e) => setSearch(e.target.value)} />
              <select aria-label="Task setting" value={setting} onChange={(e) => setSetting(e.target.value)}>
                <option value="all">All settings</option>
                {settings.map((name) => <option value={name} key={name}>{name}</option>)}
              </select>
            </div>
            <p className="dataset-result-count" role="status">Showing {visible.length} of {samples.length} tasks</p>
          </>}
          {visible.map((s) => (
            <button
              key={s.id}
              className="recent-item"
              onClick={() => onLoaded(s)}
            >
              <div className="meta">
                <div className="name">
                  {s.task_name || s.query.slice(0, 80) || s.id}
                </div>
                <div className="sub">
                  {s.dataset?.setting && <><b>{s.dataset.setting}</b> · </>}
                  {s.id} · {s.services.length} services · {s.step_count} steps
                </div>
              </div>
            </button>
          ))}
          {dataset && visible.length === 0 && <p className="dataset-empty">No tasks match these filters.</p>}
        </div>
      )}
    </section>
  );
}
