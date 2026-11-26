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

import { useEffect, useMemo, useState } from 'react';
import { api, svcColor, svcInitials } from '../api';
import type { DiffEntry, EnvStatus, SampleSummary } from '../types';
import JsonTree from './JsonTree';

type DbStates = Record<string, Record<string, unknown>>;

export default function DatabaseView({
  sample, envStatus, diff, environment,
}: {
  sample: SampleSummary;
  envStatus: EnvStatus;
  diff: { computed: DiffEntry[] | null; reference: DiffEntry[] | null } | null;
  environment?: string;
}) {
  const [variant, setVariant] = useState<'initial' | 'final'>('initial');
  const [states, setStates] = useState<Record<string, DbStates>>({});
  const [service, setService] = useState<string | null>(null);
  const [collection, setCollection] = useState<string | null>(null);
  const [filter, setFilter] = useState('');
  const [loadErr, setLoadErr] = useState<Record<string, string>>({});
  const context = `${sample.id}\u0000${environment ?? ''}`;
  const [stateContext, setStateContext] = useState(context);
  const contextMatches = stateContext === context;
  const activeVariant = contextMatches ? variant : 'initial';

  useEffect(() => {
    if (contextMatches) return;
    setStateContext(context);
    setVariant('initial');
    setStates({});
    setService(null);
    setCollection(null);
    setFilter('');
    setLoadErr({});
  }, [context, contextMatches]);

  useEffect(() => {
    if (
      !contextMatches || envStatus.status !== 'done' ||
      states[variant] || loadErr[variant]
    ) {
      return;
    }
    let cancelled = false;
    api.db(sample.id, variant, environment)
      .then((data) => {
        if (!cancelled) setStates((prev) => ({ ...prev, [variant]: data }));
      })
      .catch((e) => {
        if (!cancelled) {
          const msg = e instanceof Error ? e.message : String(e);
          setLoadErr((prev) => ({ ...prev, [variant]: msg }));
        }
      });
    return () => { cancelled = true; };
  }, [
    contextMatches, envStatus.status, variant, sample.id, states, loadErr,
    environment,
  ]);

  // Effects run after rendering. Guarding the cache here ensures the previous
  // sample or environment is never displayed while the reset takes effect.
  const db = contextMatches ? states[activeVariant] : undefined;
  const activeLoadErr = contextMatches ? loadErr[activeVariant] : undefined;
  const services = db ? Object.keys(db) : [];
  const activeService = service && services.includes(service)
    ? service
    : services[0] ?? null;
  const svcState = (activeService && db?.[activeService]) as
    | Record<string, unknown>
    | undefined;
  const collections = svcState ? Object.keys(svcState) : [];
  const activeCollection = collection && collections.includes(collection)
    ? collection
    : collections[0] ?? null;

  // Badges/highlights follow the same source as the Final state shown:
  // the reference diff when the sample has one, replay-derived otherwise.
  const entries = useMemo(
    () => diff?.reference ?? diff?.computed ?? [],
    [diff],
  );

  const touched = useMemo(() => {
    const m = new Map<string, number>();
    for (const e of entries) {
      if (e.path.length >= 2) {
        const key = `${e.path[0]}/${e.path[1]}`;
        m.set(key, (m.get(key) ?? 0) + 1);
      }
    }
    return m;
  }, [entries]);

  const addedIds = useMemo(() => {
    const s = new Set<string>();
    for (const e of entries) {
      if (
        e.op === 'added' &&
        e.path.length === 3 &&
        e.path[0] === activeService &&
        e.path[1] === activeCollection
      ) {
        s.add(e.path[2]);
      }
    }
    return s;
  }, [entries, activeService, activeCollection]);

  if (envStatus.status !== 'done') {
    return (
      <div className="empty-note" style={{ flex: 1 }}>
        {envStatus.status === 'error' ? (
          <>Environment failed: {envStatus.error}</>
        ) : (
          <>
            <div><span className="spinner" /></div>
            Preparing environment state…
          </>
        )}
      </div>
    );
  }
  if (!db) {
    return (
      <div className="empty-note" style={{ flex: 1 }}>
        {activeLoadErr ? (
          <>Failed to load {activeVariant} state: {activeLoadErr}</>
        ) : (
          <><span className="spinner" /> Loading {activeVariant} state…</>
        )}
      </div>
    );
  }

  const value = activeCollection && svcState
    ? filterValue(svcState[activeCollection], filter)
    : undefined;

  return (
    <>
      <aside className="db-sidebar">
        <h3 className="pane-title">Services</h3>
        {services.map((s) => (
          <button
            key={s}
            className={`svc-item${s === activeService ? ' active' : ''}`}
            onClick={() => { setService(s); setCollection(null); }}
          >
            <span
              className="svc-dot"
              style={{ background: svcColor(s, sample.services) }}
            >
              {svcInitials(s)}
            </span>
            {s}
            <span className="count">
              {Object.keys((db[s] as object) ?? {}).length}
            </span>
          </button>
        ))}
      </aside>
      <aside className="db-collections">
        <h3 className="pane-title">{activeService}</h3>
        {collections.map((c) => {
          const badge = touched.get(`${activeService}/${c}`);
          const v = svcState?.[c];
          const count = v && typeof v === 'object'
            ? Object.keys(v as object).length
            : undefined;
          return (
            <button
              key={c}
              className={`coll-item${c === activeCollection ? ' active' : ''}`}
              onClick={() => setCollection(c)}
            >
              {c}
              {badge && activeVariant === 'final' && (
                <span className="badge-new">±{badge}</span>
              )}
              {count !== undefined && <span className="count">{count}</span>}
            </button>
          );
        })}
      </aside>
      <div className="db-main">
        <div className="db-main-bar">
          <div className="mini-seg">
            {(['initial', 'final'] as const).map((v) => (
              <button
                key={v}
                className={activeVariant === v ? 'active' : ''}
                onClick={() => setVariant(v)}
              >
                {v === 'initial' ? 'Initial' : 'Final'}
              </button>
            ))}
          </div>
          <span className="crumb">
            {activeService} · {activeCollection}
          </span>
          <div className="search-field">
            ⌕
            <input
              placeholder="Filter keys and values…"
              value={filter}
              onChange={(e) => setFilter(e.target.value)}
            />
          </div>
        </div>
        <div className="json-pane">
          {value !== undefined ? (
            <JsonTree
              value={value}
              defaultOpenDepth={2}
              highlight={(name, depth) =>
                depth === 1 && name !== null && addedIds.has(name) &&
                activeVariant === 'final'
              }
            />
          ) : (
            <div className="empty-note">No data</div>
          )}
        </div>
      </div>
    </>
  );
}

/** Keep entries whose key or JSON text contains the filter (top level only). */
function filterValue(value: unknown, filter: string): unknown {
  if (!filter.trim() || value === null || typeof value !== 'object') {
    return value;
  }
  const q = filter.toLowerCase();
  if (Array.isArray(value)) {
    return value.filter((v) => JSON.stringify(v).toLowerCase().includes(q));
  }
  return Object.fromEntries(
    Object.entries(value as Record<string, unknown>).filter(
      ([k, v]) =>
        k.toLowerCase().includes(q) ||
        JSON.stringify(v).toLowerCase().includes(q),
    ),
  );
}
