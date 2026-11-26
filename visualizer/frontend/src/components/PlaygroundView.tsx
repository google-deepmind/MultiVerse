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

import { useEffect, useRef, useState } from 'react';
import { api } from '../api';
import type { EnvStatus, Playground, PlaygroundMode, PlaygroundModes, SampleSummary } from '../types';

const TOOLS_ONLY_MODES: PlaygroundModes = { tools: { label: 'Tools and state', available: true } };

function initialMode(modes: PlaygroundModes, preferred?: PlaygroundMode): PlaygroundMode {
  if (preferred && modes[preferred]?.available) return preferred;
  return modes.desktop?.available ? 'desktop' : 'tools';
}

function fmtSimTime(iso: string | null): string | null {
  if (!iso) return null;
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString(undefined, {
    month: 'short', day: 'numeric', year: 'numeric',
    hour: 'numeric', minute: '2-digit',
  });
}

export default function PlaygroundView({
  sample, envStatus, hidden = false, environment, readOnly = false,
  modes = TOOLS_ONLY_MODES, defaultMode,
}: {
  sample: SampleSummary;
  envStatus: EnvStatus;
  hidden?: boolean;
  environment?: string;
  readOnly?: boolean;
  modes?: PlaygroundModes;
  defaultMode?: PlaygroundMode;
}) {
  const [variant, setVariant] = useState<'initial' | 'final'>('initial');
  const [mode, setMode] = useState<PlaygroundMode>(() => initialMode(modes, defaultMode));
  const [instance, setInstance] = useState<Playground | null>(null);
  const [phase, setPhase] = useState<'idle' | 'starting' | 'ready' | 'error' | 'expired'>('idle');
  const [error, setError] = useState<string | null>(null);
  const [pushing, setPushing] = useState(false);
  // Bumped after every successful state push: remounts the iframe so the GUI
  // boots fresh on the new snapshot (open app windows would otherwise keep
  // showing stale data until manually re-opened).
  const [frameEpoch, setFrameEpoch] = useState(0);
  const [justReloaded, setJustReloaded] = useState(false);
  const instanceRef = useRef<Playground | null>(null);
  instanceRef.current = instance;
  const busyRef = useRef(false);
  const requestVersion = useRef(0);
  const mounted = useRef(true);

  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; requestVersion.current += 1; };
  }, []);

  // Keep the instance alive while this view is mounted; if the backend
  // reaped it (idle timeout or max age), surface that instead of a dead frame.
  useEffect(() => {
    const t = setInterval(() => {
      const inst = instanceRef.current;
      if (inst) {
        void api.heartbeat(inst.id).catch(() => {
          if (mounted.current && !busyRef.current && instanceRef.current?.id === inst.id) {
            setInstance(null);
            setPhase('expired');
          }
        });
      }
    }, 60_000);
    return () => clearInterval(t);
  }, []);

  async function spawn(v: 'initial' | 'final') {
    if (busyRef.current || !modes[mode]?.available) return;
    busyRef.current = true;
    const version = ++requestVersion.current;
    setPhase('starting');
    setError(null);
    try {
      const inst = await api.spawnPlayground(sample.id, v, environment, mode);
      if (!mounted.current || version !== requestVersion.current) return;
      setInstance(inst);
      setPhase('ready');
    } catch (e) {
      if (!mounted.current || version !== requestVersion.current) return;
      setError(e instanceof Error ? e.message : String(e));
      setPhase('error');
    } finally {
      if (version === requestVersion.current) busyRef.current = false;
    }
  }

  async function switchVariant(v: 'initial' | 'final') {
    if (busyRef.current || phase === 'starting') return;
    if (!instance || phase !== 'ready') {
      setVariant(v);
      return;
    }
    // Public viewers select a separate cached snapshot. Editable sessions
    // continue to load a new state into the existing playground instance.
    busyRef.current = true;
    const version = ++requestVersion.current;
    setPushing(true);
    setError(null);
    try {
      if (readOnly) {
        const next = await api.spawnPlayground(sample.id, v, environment, mode);
        if (!mounted.current || version !== requestVersion.current) return;
        setInstance(next);
      } else {
        await api.pushPlayground(instance.id, sample.id, v, environment, mode);
        if (!mounted.current || version !== requestVersion.current) return;
        setInstance((current) => current ? { ...current, variant: v } : current);
      }
      setVariant(v);
      setFrameEpoch((e) => e + 1);
      setJustReloaded(true);
      setTimeout(() => setJustReloaded(false), 2500);
    } catch (e) {
      if (!mounted.current || version !== requestVersion.current) return;
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      if (mounted.current && version === requestVersion.current) {
        busyRef.current = false;
        setPushing(false);
      }
    }
  }

  async function switchMode(nextMode: PlaygroundMode) {
    if (busyRef.current || nextMode === mode || !modes[nextMode]?.available) return;
    if (!instance || phase !== 'ready') {
      setMode(nextMode);
      setError(null);
      return;
    }
    busyRef.current = true;
    const version = ++requestVersion.current;
    setPushing(true);
    setError(null);
    try {
      const next = await api.spawnPlayground(sample.id, variant, environment, nextMode);
      if (!mounted.current || version !== requestVersion.current) return;
      setInstance(next);
      setMode(nextMode);
      setFrameEpoch((e) => e + 1);
      setPhase('ready');
    } catch (e) {
      if (!mounted.current || version !== requestVersion.current) return;
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      if (mounted.current && version === requestVersion.current) {
        busyRef.current = false;
        setPushing(false);
      }
    }
  }

  async function stop() {
    if (busyRef.current) return;
    busyRef.current = true;
    const version = ++requestVersion.current;
    if (instance) {
      await api.stopPlayground(instance.id).catch(() => undefined);
    }
    if (!mounted.current || version !== requestVersion.current) return;
    busyRef.current = false;
    setInstance(null);
    setPhase('idle');
  }

  const envReady = envStatus.status === 'done';
  const warnings: string[] = [];
  if (instance?.compat?.missing_in_apis?.length) {
    warnings.push(`not in APIs dir: ${instance.compat.missing_in_apis.join(', ')}`);
  }
  if (instance?.compat?.missing_gui_app?.length) {
    warnings.push(`no GUI app: ${instance.compat.missing_gui_app.join(', ')}`);
  }

  return (
    <section className="screen pg-screen" hidden={hidden}>
      <div className="pg-bar">
        <label className="pg-mode-select">
          <span>View</span>
          <select aria-label="Playground view" value={mode}
            disabled={pushing || phase === 'starting'}
            onChange={(e) => void switchMode(e.target.value as PlaygroundMode)}>
            {(['desktop', 'tools'] as const).filter((name) => modes[name]).map((name) => (
              <option key={name} value={name} disabled={!modes[name]?.available}>
                {modes[name]?.label}{modes[name]?.available ? '' : ' (unavailable)'}
              </option>
            ))}
          </select>
        </label>
        <div className="mini-seg">
          {(['initial', 'final'] as const).map((v) => (
            <button
              key={v}
              className={variant === v ? 'active' : ''}
              disabled={pushing || phase === 'starting'}
              onClick={() => void switchVariant(v)}
            >
              {v === 'initial' ? 'Initial state' : 'Final state'}
            </button>
          ))}
        </div>
        <div className="pg-status">
          <span
            className={`dot ${phase === 'ready' ? 'on' : phase === 'starting' ? 'starting' : ''}`}
          />
          {phase === 'ready' && instance ? (
            <>
              Running ·{' '}
              {instance.services.length} services
              {pushing && <> · reloading…</>}
              {justReloaded && !pushing && (
                <span style={{ color: 'var(--green)', fontWeight: 590 }}>
                  {' '}· State loaded ✓
                </span>
              )}
            </>
          ) : phase === 'starting' ? (
            'Starting playground…'
          ) : phase === 'expired' ? (
            'Playground expired (time limit) — start it again'
          ) : (
            'Not running'
          )}
        </div>
        {warnings.map((w) => (
          <div className="pg-warning" key={w}>⚠︎ {w}</div>
        ))}
        <div className="pg-actions">
          {phase === 'ready' && instance ? (
            <>
              {!readOnly && <button
                className="btn"
                disabled={pushing}
                onClick={() => void switchVariant(variant)}
              >
                Reload DB state
              </button>}
              <button
                className="btn"
                onClick={() => window.open(instance.url, '_blank')}
              >
                Open in new tab ↗
              </button>
              {!readOnly && <button className="btn danger" disabled={pushing} onClick={() => void stop()}>
                Stop
              </button>}
            </>
          ) : (
            <button
              className="btn primary"
              disabled={!envReady || phase === 'starting' || !modes[mode]?.available}
              onClick={() => void spawn(variant)}
            >
              {envReady ? 'Start playground' : 'Waiting for environment…'}
            </button>
          )}
        </div>
      </div>
      {error && <div className="pg-error">{error}</div>}
      <div className="pg-frame-wrap">
        <div className="mac-window">
          <div className="mac-titlebar">
            <div className="traffic"><span className="r" /><span className="y" /><span className="g" /></div>
            <div className="mac-title">
              {modes[mode]?.label || 'Playground'} · <code>{variant}</code>
              {readOnly && ' · Read-only'}
              {sample.current_time && (
                <> · frozen at {fmtSimTime(sample.current_time)}</>
              )}
            </div>
          </div>
          <div className="pg-desktop">
            {phase === 'ready' && instance ? (
              <iframe
                key={frameEpoch}
                src={instance.url}
                title="Playground"
                sandbox="allow-scripts allow-same-origin allow-forms allow-popups"
              />
            ) : (
              <div className="pg-placeholder">
                {phase === 'starting' ? (
                  <>
                    <span className="spinner" />
                    <div className="big">Starting playground…</div>
                    <div>Spawning the playground GUI and preloading DB state</div>
                  </>
                ) : (
                  <>
                    <div className="big">Playground not running</div>
                    <div>
                      Start it to {readOnly ? 'browse' : 'interact with'} each service's app, fed by this
                      sample's {variant} DB state
                    </div>
                  </>
                )}
              </div>
            )}
          </div>
        </div>
      </div>
    </section>
  );
}
