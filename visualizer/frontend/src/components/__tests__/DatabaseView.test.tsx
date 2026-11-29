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

/**
 * Database view coverage: env states (running/error/done), per-variant
 * fetching (Initial <-> Final), fetch-failure error display, and that the
 * fetch is issued for the ACTIVE environment.
 */
import {
  act, cleanup, fireEvent, render, screen, waitFor,
} from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import type { SampleSummary } from '../../types';

vi.mock('../../api', () => ({
  api: { db: vi.fn() },
  svcColor: () => '#888',
  svcInitials: (s: string) => s.slice(0, 2),
}));

import { api } from '../../api';
import DatabaseView from '../DatabaseView';

const mocked = api as unknown as Record<string, ReturnType<typeof vi.fn>>;

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.clearAllMocks();
});

const SAMPLE: SampleSummary = {
  id: 's1', task_id: 's1', query: 'q',
  services: ['clock'], step_count: 1, step_kinds: {}, tool_call_count: 0,
  gold_trajectory_count: 1, current_time: null, has_reference_diff: true,
  task_name: null, uploaded_at: 1,
};
const DB = { clock: { alarms: { 'ALARM-1': { label: 'Wake up' } } } };

it('shows progress while the environment is computing', () => {
  render(
    <DatabaseView
      sample={SAMPLE}
      envStatus={{ status: 'running' }}
      diff={null}
      environment="default"
    />,
  );
  expect(screen.getByText('Preparing environment state…')).toBeTruthy();
  expect(screen.queryByText(/replaying trajectory/)).toBeNull();
  expect(mocked.db).not.toHaveBeenCalled();
});

it('shows the environment error instead of a spinner', () => {
  render(
    <DatabaseView
      sample={SAMPLE}
      envStatus={{ status: 'error', error: 'No module named gridwell_mail' }}
      diff={null}
      environment="default"
    />,
  );
  expect(screen.getByText(/Environment failed: No module named gridwell_mail/)).toBeTruthy();
});

it('renders services, collections and records once loaded', async () => {
  mocked.db.mockResolvedValue(DB);
  render(
    <DatabaseView
      sample={SAMPLE}
      envStatus={{ status: 'done' }}
      diff={null}
      environment="default"
    />,
  );
  await waitFor(() => expect(screen.getAllByText('clock').length).toBeGreaterThan(0));
  expect(screen.getAllByText('alarms').length).toBeGreaterThan(0);
  expect(mocked.db).toHaveBeenCalledWith('s1', 'initial', 'default');
  expect(mocked.db).toHaveBeenCalledTimes(1);
});

it('fetches the other variant when toggling Initial -> Final', async () => {
  mocked.db.mockResolvedValue(DB);
  render(
    <DatabaseView
      sample={SAMPLE}
      envStatus={{ status: 'done' }}
      diff={null}
      environment="default"
    />,
  );
  await waitFor(() => expect(screen.getAllByText('clock').length).toBeGreaterThan(0));
  fireEvent.click(screen.getByText('Final'));
  await waitFor(() =>
    expect(mocked.db).toHaveBeenCalledWith('s1', 'final', 'default'),
  );
});

it('a failed state fetch shows an error, not an endless spinner', async () => {
  mocked.db.mockRejectedValue(new Error('env cache corrupted'));
  render(
    <DatabaseView
      sample={SAMPLE}
      envStatus={{ status: 'done' }}
      diff={null}
      environment="default"
    />,
  );
  await waitFor(() =>
    expect(
      screen.getByText(/Failed to load initial state: env cache corrupted/),
    ).toBeTruthy(),
  );
  expect(screen.queryByText(/Loading initial state/)).toBeNull();
});

it('does not show cached database state after changing samples', async () => {
  type DatabaseState = Record<string, Record<string, unknown>>;
  let resolveFresh!: (value: DatabaseState) => void;
  const freshState = new Promise<DatabaseState>((resolve) => {
    resolveFresh = resolve;
  });
  mocked.db
    .mockResolvedValueOnce({ clock: { alarms: { old: { label: 'Sample A' } } } })
    .mockReturnValueOnce(freshState);
  const { rerender } = render(
    <DatabaseView
      sample={SAMPLE}
      envStatus={{ status: 'done' }}
      diff={null}
      environment="default"
    />,
  );
  await waitFor(() => expect(screen.getByText(/old/)).toBeTruthy());

  rerender(
    <DatabaseView
      sample={{ ...SAMPLE, id: 's2' }}
      envStatus={{ status: 'done' }}
      diff={null}
      environment="default"
    />,
  );

  expect(screen.queryByText(/old/)).toBeNull();
  expect(screen.getByText(/Loading initial state/)).toBeTruthy();
  expect(mocked.db).toHaveBeenLastCalledWith('s2', 'initial', 'default');
  expect(mocked.db).toHaveBeenCalledTimes(2);

  await act(async () => {
    resolveFresh({ clock: { alarms: { fresh: { label: 'Sample B' } } } });
  });
  await waitFor(() => expect(screen.getByText(/fresh/)).toBeTruthy());
});

it('does not reuse cached database state after changing environments', async () => {
  mocked.db.mockImplementation((_id: string, _variant: string, env?: string) =>
    Promise.resolve(
      env === 'default'
        ? { clock: { alarms: { old: { label: 'Environment 3' } } } }
        : { cliptok: { posts: { fresh: { caption: 'Environment 4' } } } },
    ),
  );
  const { rerender } = render(
    <DatabaseView
      sample={SAMPLE}
      envStatus={{ status: 'done' }}
      diff={null}
      environment="default"
    />,
  );
  await waitFor(() => expect(screen.getByText(/old/)).toBeTruthy());

  rerender(
    <DatabaseView
      sample={SAMPLE}
      envStatus={{ status: 'done' }}
      diff={null}
      environment="alternate"
    />,
  );

  await waitFor(() => expect(screen.getByText(/fresh/)).toBeTruthy());
  expect(screen.queryByText(/old/)).toBeNull();
  expect(mocked.db).toHaveBeenLastCalledWith('s1', 'initial', 'alternate');
  expect(mocked.db).toHaveBeenCalledTimes(2);
});
