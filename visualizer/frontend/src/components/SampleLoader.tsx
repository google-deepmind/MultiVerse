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

import { useRef, useState } from 'react';
import multiverseLockupInverse from '../../../branding/multiverse-service-orbit-lockup-inverse.svg';
import multiverseLockup from '../../../branding/multiverse-service-orbit-lockup.svg';
import { api } from '../api';
import type { DatasetInfo, EnvironmentInfo, SampleSummary } from '../types';
import type { Theme } from './ThemeToggle';

export default function SampleLoader({
  theme = 'dark', samples, environments, envName, onEnvChange, onLoaded, refresh, readOnly = false, dataset,
}: {
  theme?: Theme;
  samples: SampleSummary[];
  environments: Record<string, EnvironmentInfo>;
  envName: string;
  onEnvChange: (name: string) => void;
  onLoaded: (s: SampleSummary) => void;
  refresh: () => void;
  readOnly?: boolean;
  dataset?: DatasetInfo;
}) {
  const fileRef = useRef<HTMLInputElement>(null);
  const [dragging, setDragging] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [search, setSearch] = useState('');
  const [setting, setSetting] = useState('all');

  async function ingest(file: File) {
    setError(null);
    setBusy(true);
    try {
      const raw = await file.text();
      const summary = await api.uploadSample(raw);
      refresh();
      onLoaded(summary);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  const envKeys = Object.keys(environments);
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
      {!readOnly && <div
        className={`dropzone${dragging ? ' dragging' : ''}`}
        tabIndex={0}
        role="button"
        onClick={() => fileRef.current?.click()}
        onKeyDown={(e) => e.key === 'Enter' && fileRef.current?.click()}
        onDragOver={(e) => { e.preventDefault(); setDragging(true); }}
        onDragLeave={() => setDragging(false)}
        onDrop={(e) => {
          e.preventDefault();
          setDragging(false);
          const f = e.dataTransfer.files?.[0];
          if (f) void ingest(f);
        }}
      >
        <div className="dz-icon">{busy ? <span className="spinner" /> : '⤓'}</div>
        <div className="dz-title">Drop a task sample here</div>
        <div className="dz-hint">
          JSON dump from multiverse CLI&nbsp;&nbsp;·&nbsp;&nbsp;or{' '}
          <span className="browse">browse files</span>
        </div>
        <input
          ref={fileRef}
          type="file"
          accept=".json,application/json"
          hidden
          onChange={(e) => {
            const f = e.target.files?.[0];
            if (f) void ingest(f);
            e.target.value = '';
          }}
        />
      </div>}
      {error && <div className="loader-error">{error}</div>}
      {!readOnly && <div className="env-select-row">
        <span className="label">Environment</span>
        <select
          value={envName}
          onChange={(e) => onEnvChange(e.target.value)}
          aria-label="Environment"
        >
          {envKeys.map((k) => (
            <option key={k} value={k}>
              {k}{environments[k].gui_bundle_ok ? '' : ' (no GUI bundle)'}
            </option>
          ))}
        </select>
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
