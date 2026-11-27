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

import type {
  DiffEntry, EnvStatus, Playground, PlaygroundMode, SampleSummary, Trajectory, VisualizerConfig,
} from './types';

async function req<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(path, init);
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const body = await res.json();
      if (typeof body.detail === 'string') {
        detail = body.detail;
      } else if (Array.isArray(body.detail)) {
        detail = body.detail
          .map((entry: { msg?: unknown }) => typeof entry?.msg === 'string' ? entry.msg : '')
          .filter(Boolean).join('; ') || detail;
      } else if (typeof body.error === 'string') {
        detail = body.error;
      }
    } catch { /* keep statusText */ }
    throw new Error(detail);
  }
  return res.json() as Promise<T>;
}

export const api = {
  config: () =>
    req<VisualizerConfig>('/api/config'),
  samples: () => req<SampleSummary[]>('/api/samples'),
  sample: (id: string) => req<SampleSummary>(`/api/samples/${id}`),
  uploadSample: (raw: string) =>
    req<SampleSummary>('/api/samples', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: raw,
    }),
  trajectory: (id: string) => req<Trajectory>(`/api/samples/${id}/trajectory`),
  startEnv: (id: string, environment?: string) =>
    req<EnvStatus>(
      `/api/samples/${id}/env${environment ? `?environment=${environment}` : ''}`,
      { method: 'POST' },
    ),
  envStatus: (id: string, environment?: string) =>
    req<EnvStatus>(
      `/api/samples/${id}/env/status${environment ? `?environment=${environment}` : ''}`,
    ),
  db: (id: string, variant: 'initial' | 'final', environment?: string) =>
    req<Record<string, Record<string, unknown>>>(
      `/api/samples/${id}/db/${variant}${environment ? `?environment=${environment}` : ''}`,
    ),
  dbDiff: (id: string, environment?: string) =>
    req<{ computed: DiffEntry[] | null; reference: DiffEntry[] | null }>(
      `/api/samples/${id}/db_diff${environment ? `?environment=${environment}` : ''}`,
    ),
  playgrounds: () => req<Playground[]>('/api/playgrounds'),
  spawnPlayground: (
    sampleId: string, variant: 'initial' | 'final', environment?: string, viewMode?: PlaygroundMode,
  ) =>
    req<Playground>('/api/playgrounds', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ sample_id: sampleId, variant, environment, view_mode: viewMode }),
    }),
  stopPlayground: (id: string) =>
    req<{ ok: boolean }>(`/api/playgrounds/${id}`, { method: 'DELETE' }),
  pushPlayground: (
    id: string, sampleId: string, variant: string, environment?: string, viewMode?: PlaygroundMode,
  ) =>
    req<unknown>(`/api/playgrounds/${id}/push`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ sample_id: sampleId, variant, environment, view_mode: viewMode }),
    }),
  heartbeat: (id: string) =>
    req<{ ok: boolean }>(`/api/playgrounds/${id}/heartbeat`, { method: 'POST' }),
};

const SVC_PALETTE = [
  '#4285F4', '#FF7A59', '#C13584', '#34C759', '#FF9F0A',
  '#1D1D1F', '#8E8E93', '#AF52DE', '#30B0C7', '#5856D6',
];

export function svcColor(name: string, all: string[]): string {
  const idx = all.indexOf(name);
  return SVC_PALETTE[(idx >= 0 ? idx : name.length) % SVC_PALETTE.length];
}

export function svcInitials(name: string): string {
  const parts = name.split('_').filter(Boolean);
  if (parts.length >= 2) return (parts[0][0] + parts[1][0]).toUpperCase();
  return name.slice(0, 2);
}
