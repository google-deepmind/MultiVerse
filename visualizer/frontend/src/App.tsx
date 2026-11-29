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

import { useCallback, useEffect, useState } from 'react';
import multiverseMarkInverse from '../../branding/multiverse-service-orbit-mark-inverse.svg';
import multiverseMark from '../../branding/multiverse-service-orbit-mark.svg';
import { api } from './api';
import DatabaseView from './components/DatabaseView';
import DiffView from './components/DiffView';
import PlaygroundView from './components/PlaygroundView';
import SampleLoader from './components/SampleLoader';
import ThemeToggle, { useTheme } from './components/ThemeToggle';
import GoldTrajectoryView from './components/GoldTrajectoryView';
import type {
  DatasetInfo, DiffEntry, EnvStatus, PlaygroundMode, PlaygroundModes, SampleSummary, GoldTrajectory,
} from './types';

type Tab = 'gold_trajectory' | 'database' | 'diff' | 'playground';
const TABS: { id: Tab; label: string }[] = [
  { id: 'gold_trajectory', label: 'Gold trajectory' },
  { id: 'database', label: 'Database' },
  { id: 'diff', label: 'Diff' },
  { id: 'playground', label: 'Playground' },
];

const ENV_LABEL: Record<EnvStatus['status'], string> = {
  pending: 'Environment pending',
  running: 'Preparing environment…',
  done: 'Environment ready',
  error: 'Environment failed',
};

// Replay verification (per-step badges, replay-vs-reference diff pane) is
// hidden by default; open the app with ?debug to inspect it.
const DEBUG = new URLSearchParams(window.location.search).has('debug');

export default function App() {
  const [theme, toggleTheme] = useTheme();
  const [envName, setEnvName] = useState('default');
  const [readOnly, setReadOnly] = useState(false);
  const [dataset, setDataset] = useState<DatasetInfo>();
  const [playgroundModes, setPlaygroundModes] = useState<PlaygroundModes>();
  const [defaultPlaygroundMode, setDefaultPlaygroundMode] = useState<PlaygroundMode>();
  const [configReady, setConfigReady] = useState(false);
  const [configError, setConfigError] = useState<string | null>(null);
  const [sampleList, setSampleList] = useState<SampleSummary[]>([]);
  const [sample, setSample] = useState<SampleSummary | null>(null);
  const [tab, setTab] = useState<Tab>('gold_trajectory');
  const [goldTrajectory, setGoldTrajectory] = useState<GoldTrajectory | null>(null);
  const [goldTrajectoryError, setGoldTrajectoryError] = useState<string | null>(null);
  const [envStatus, setEnvStatus] = useState<EnvStatus>({ status: 'pending' });
  const [diff, setDiff] = useState<{
    computed: DiffEntry[] | null;
    reference: DiffEntry[] | null;
  } | null>(null);
  const [diffError, setDiffError] = useState<string | null>(null);

  const errMsg = (e: unknown) => (e instanceof Error ? e.message : String(e));

  const refreshSamples = useCallback(() => {
    void api.samples().then(setSampleList).catch(() => setSampleList([]));
  }, []);

  useEffect(() => {
    void api.config().then((c) => {
      setReadOnly(Boolean(c.read_only));
      setDataset(c.dataset);
      setPlaygroundModes(c.playground_modes);
      setDefaultPlaygroundMode(c.default_playground_mode);
      // The backend lists the API release named by --api_version first.
      const names = Object.keys(c.environments);
      if (names.length && !names.includes('default')) setEnvName(names[0]);
      setConfigReady(true);
    }).catch((e) => setConfigError(errMsg(e)));
    refreshSamples();
  }, [refreshSamples]);

  // On sample load: fetch the gold trajectory, kick the env worker, poll status.
  // `cancelled` gates every write (no cross-sample bleed); `settled` stops a
  // late startEnv snapshot from regressing a done/error status.
  useEffect(() => {
    if (!sample || !configReady) return;
    const sid = sample.id;
    let cancelled = false;
    let settled = false;

    setGoldTrajectory(null);
    setGoldTrajectoryError(null);
    setDiff(null);
    setDiffError(null);
    setEnvStatus({ status: 'pending' });

    api.goldTrajectory(sid)
      .then((t) => { if (!cancelled) setGoldTrajectory(t); })
      .catch((e) => { if (!cancelled) setGoldTrajectoryError(errMsg(e)); });
    (readOnly ? api.envStatus(sid, envName) : api.startEnv(sid, envName))
      .then((s) => { if (!cancelled && !settled) setEnvStatus(s); })
      .catch(() => {
        if (!cancelled && !settled) {
          setEnvStatus({
            status: 'error',
            error: readOnly ? 'Failed to read the cached environment' : 'Failed to start the environment worker',
          });
        }
      });

    let pollFailures = 0;
    const poll = setInterval(() => {
      api.envStatus(sid, envName)
        .then((s) => {
          if (cancelled) return;
          pollFailures = 0;
          setEnvStatus(s);
          if (s.status === 'done' || s.status === 'error') {
            settled = true;
            clearInterval(poll);
            if (s.status === 'done') {
              // Refresh the gold trajectory (replay badges) + diff now env is ready.
              api.goldTrajectory(sid)
                .then((t) => { if (!cancelled) setGoldTrajectory(t); })
                .catch((e) => { if (!cancelled) setGoldTrajectoryError(errMsg(e)); });
              api.dbDiff(sid, envName)
                .then((d) => { if (!cancelled) setDiff(d); })
                .catch((e) => { if (!cancelled) setDiffError(errMsg(e)); });
            }
          }
        })
        .catch((e) => {
          // Tolerate transient failures, but give up after several in a row
          // instead of spinning forever against a dead backend.
          pollFailures += 1;
          if (pollFailures >= 4 && !cancelled && !settled) {
            settled = true;
            clearInterval(poll);
            setEnvStatus({
              status: 'error',
              error: `Lost contact with the server while preparing the environment (${errMsg(e)})`,
            });
          }
        });
    }, 1500);
    return () => { cancelled = true; clearInterval(poll); };
  }, [sample, envName, readOnly, configReady]);

  if (!configReady) {
    return <div className="app"><section className="screen loader-screen">
      {configError ? <div role="alert">Failed to load visualizer: {configError}</div>
        : <div role="status">Loading Task Visualizer…</div>}
    </section></div>;
  }

  if (!sample) {
    return (
      <div className="app">
        <SampleLoader
          theme={theme}
          onToggleTheme={toggleTheme}
          samples={sampleList}
          onLoaded={(s) => { setSample(s); setTab('gold_trajectory'); }}
          readOnly={readOnly}
          dataset={dataset}
        />
      </div>
    );
  }

  const dotCls =
    envStatus.status === 'done' ? 'ready'
    : envStatus.status === 'running' ? 'working'
    : envStatus.status === 'error' ? 'error' : '';

  return (
    <div className="app">
      <header className="toolbar">
        <div
          className="brand"
          onClick={() => { setSample(null); refreshSamples(); }}
          role="button"
          tabIndex={0}
        >
          <img className="brand-mark" src={theme === 'dark' ? multiverseMarkInverse : multiverseMark}
            alt="MultiVerse" width="32" height="32" />
          <span className="brand-name">Task Visualizer</span>
        </div>
        <div className="sample-chip">
          <span className="dot" />
          <code>{sample.id}</code>
        </div>
        <nav className="segmented">
          {TABS.map((t) => (
            <button
              key={t.id}
              className={tab === t.id ? 'active' : ''}
              onClick={() => setTab(t.id)}
            >
              {t.label}
            </button>
          ))}
        </nav>
        <div className="toolbar-right">
          {sample.dataset && <a className="dataset-task-link" href={sample.dataset.source_url}
            target="_blank" rel="noreferrer">
            {sample.dataset.setting} · {sample.dataset.revision} · {sample.dataset.split}
          </a>}
          {readOnly && <span className="read-only-label">Read-only</span>}
          <div className="env-pill" title={envStatus.error}>
            <span className={`dot ${dotCls}`} />
            {ENV_LABEL[envStatus.status]}
          </div>
          <ThemeToggle theme={theme} onToggle={toggleTheme} />
        </div>
      </header>

      {/* All panes stay mounted (hidden via CSS) so per-tab state — most
          importantly the playground iframe and its running GUI — survives
          tab switches instead of being torn down and respawned. */}
      <section className="screen" hidden={tab !== 'gold_trajectory'}>
        <GoldTrajectoryView
          sample={sample}
          goldTrajectory={goldTrajectory}
          error={goldTrajectoryError}
          debug={DEBUG}
        />
      </section>
      <section className="screen" hidden={tab !== 'database'}>
        <DatabaseView
          sample={sample}
          envStatus={envStatus}
          diff={diff}
          environment={envName}
        />
      </section>
      <section className="screen" hidden={tab !== 'diff'}>
        <DiffView
          envStatus={envStatus}
          computed={diff?.computed ?? null}
          reference={diff?.reference ?? null}
          loadError={diffError}
          debug={DEBUG}
        />
      </section>
      <PlaygroundView
        key={`${sample.id}:${envName}`}
        sample={sample}
        envStatus={envStatus}
        hidden={tab !== 'playground'}
        environment={envName}
        readOnly={readOnly}
        modes={playgroundModes}
        defaultMode={defaultPlaygroundMode}
      />
    </div>
  );
}
