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
 * Regression: environment polling must give up with a visible error after
 * repeated failures instead of leaving a permanent spinner.
 */
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import type { SampleSummary } from '../types';

vi.mock('../api', () => ({
  api: {
    config: vi.fn(),
    samples: vi.fn(),
    trajectory: vi.fn(),
    startEnv: vi.fn(),
    envStatus: vi.fn(),
    dbDiff: vi.fn(),
    db: vi.fn(),
    playgrounds: vi.fn(),
    heartbeat: vi.fn(),
  },
  svcColor: () => '#888',
  svcInitials: (s: string) => s.slice(0, 2),
}));

import App from '../App';
import { api } from '../api';

const mocked = api as unknown as Record<string, ReturnType<typeof vi.fn>>;

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.clearAllMocks();
  vi.useRealTimers();
});

const SAMPLE: SampleSummary = {
  id: 's1', task_id: 's1', query: 'do the thing',
  services: ['clock'], step_count: 1, step_kinds: {}, tool_call_count: 0,
  trajectory_count: 1, current_time: null, has_reference_diff: true,
  task_name: null, uploaded_at: 1,
};

function happyMocks() {
  mocked.config.mockResolvedValue({
    environments: {
      default: { gui_bundle_ok: true },
      alternate: { gui_bundle_ok: true },
    },
  });
  mocked.samples.mockResolvedValue([SAMPLE]);
  mocked.trajectory.mockResolvedValue({
    trajectory_index: 0, trajectory_count: 1, steps: [],
  });
  mocked.startEnv.mockResolvedValue({ status: 'running' });
  mocked.envStatus.mockResolvedValue({ status: 'done' });
  mocked.dbDiff.mockResolvedValue({ computed: [], reference: [] });
  mocked.db.mockResolvedValue({});
  mocked.playgrounds.mockResolvedValue([]);
}

it('env polling gives up with an error after repeated failures', async () => {
  vi.useFakeTimers();
  happyMocks();
  mocked.envStatus.mockRejectedValue(new Error('backend down'));

  render(<App />);
  await vi.waitFor(() => screen.getByText(/do the thing/));
  fireEvent.click(screen.getByText(/do the thing/));

  // 4 consecutive poll failures at 1.5s each -> error, not endless spinner
  await vi.advanceTimersByTimeAsync(1500 * 5);
  expect(screen.getByText('Environment failed')).toBeTruthy();
});

it('happy path reaches ready and fetches the diff for the active env', async () => {
  vi.useFakeTimers();
  happyMocks();

  render(<App />);
  await vi.waitFor(() => screen.getByText(/do the thing/));
  fireEvent.click(screen.getByText(/do the thing/));
  await vi.advanceTimersByTimeAsync(1500 * 2);

  expect(screen.getByText('Environment ready')).toBeTruthy();
  expect(mocked.startEnv).toHaveBeenCalledWith('s1', 'default');
  expect(mocked.dbDiff).toHaveBeenCalledWith('s1', 'default');
});

it('the selected environment is used end-to-end (multi-env)', async () => {
  vi.useFakeTimers();
  happyMocks();

  render(<App />);
  await vi.waitFor(() => screen.getByText(/do the thing/));
  fireEvent.change(screen.getByLabelText('Environment'), {
    target: { value: 'alternate' },
  });
  fireEvent.click(screen.getByText(/do the thing/));
  await vi.advanceTimersByTimeAsync(1500 * 2);

  expect(mocked.startEnv).toHaveBeenCalledWith('s1', 'alternate');
  expect(mocked.envStatus).toHaveBeenCalledWith('s1', 'alternate');
  expect(mocked.dbDiff).toHaveBeenCalledWith('s1', 'alternate');
});

it('a failed trajectory fetch surfaces its error', async () => {
  vi.useFakeTimers();
  happyMocks();
  mocked.trajectory.mockRejectedValue(new Error('trajectory exploded'));

  render(<App />);
  await vi.waitFor(() => screen.getByText(/do the thing/));
  fireEvent.click(screen.getByText(/do the thing/));
  await vi.advanceTimersByTimeAsync(1500 * 2);

  expect(screen.getByText(/Failed to load trajectory: trajectory exploded/))
    .toBeTruthy();
});

it('a slow response from the previous sample never overwrites the next one', async () => {
  vi.useFakeTimers();
  happyMocks();
  const other: SampleSummary = { ...SAMPLE, id: 's2', query: 'second task' };
  mocked.samples.mockResolvedValue([SAMPLE, other]);
  let resolveA!: (v: unknown) => void;
  mocked.trajectory.mockImplementation((id: string) =>
    id === 's1'
      ? new Promise((r) => { resolveA = r; })  // sample A hangs
      : Promise.resolve({
          trajectory_index: 0, trajectory_count: 1,
          final_response: 'TRAJ-B', steps: [],
        }),
  );

  render(<App />);
  await vi.waitFor(() => screen.getByText(/do the thing/));
  fireEvent.click(screen.getByText(/do the thing/));      // open A (hangs)
  fireEvent.click(screen.getByText('Task Visualizer'));   // back to loader
  await vi.waitFor(() => screen.getByText(/second task/));
  fireEvent.click(screen.getByText(/second task/));       // open B
  await vi.advanceTimersByTimeAsync(1500 * 2);
  // A's stale response arrives AFTER B is showing:
  resolveA({
    trajectory_index: 0, trajectory_count: 1,
    final_response: 'TRAJ-A-STALE', steps: [],
  });
  await vi.advanceTimersByTimeAsync(100);

  expect(screen.getByText('TRAJ-B')).toBeTruthy();
  expect(screen.queryByText('TRAJ-A-STALE')).toBeNull();  // no data bleed
});

it('a late start error cannot replace a completed environment status', async () => {
  vi.useFakeTimers();
  happyMocks();
  let rejectStart!: (reason: Error) => void;
  mocked.startEnv.mockReturnValue(new Promise((_resolve, reject) => {
    rejectStart = reject;
  }));

  render(<App />);
  await vi.waitFor(() => screen.getByText(/do the thing/));
  fireEvent.click(screen.getByText(/do the thing/));
  await vi.advanceTimersByTimeAsync(1500 * 2);
  expect(screen.getByText('Environment ready')).toBeTruthy();

  rejectStart(new Error('late start failure'));
  await vi.advanceTimersByTimeAsync(1);

  expect(screen.getByText('Environment ready')).toBeTruthy();
  expect(screen.queryByText('Environment failed')).toBeNull();
});

it('read-only viewing reads cached status and never starts an environment worker', async () => {
  vi.useFakeTimers();
  happyMocks();
  mocked.config.mockResolvedValue({
    environments: { 'v1.1.0': { gui_bundle_ok: true } },
    read_only: true,
  });
  render(<App />);
  await vi.waitFor(() => screen.getByText(/do the thing/));
  expect(screen.queryByLabelText('Environment')).toBeNull();
  expect(screen.queryByText('Drop a task sample here')).toBeNull();
  fireEvent.click(screen.getByText(/do the thing/));
  await vi.advanceTimersByTimeAsync(1500 * 2);
  expect(screen.getByText('Environment ready')).toBeTruthy();
  expect(mocked.envStatus).toHaveBeenCalledWith('s1', 'v1.1.0');
  expect(mocked.dbDiff).toHaveBeenCalledWith('s1', 'v1.1.0');
  expect(mocked.startEnv).not.toHaveBeenCalled();
});

it('waits for access configuration before allowing task selection', async () => {
  vi.useFakeTimers();
  happyMocks();
  let resolveConfig!: (value: unknown) => void;
  mocked.config.mockReturnValue(new Promise((resolve) => { resolveConfig = resolve; }));
  render(<App />);
  await vi.advanceTimersByTimeAsync(10);
  expect(screen.getByText('Loading Task Visualizer…')).toBeTruthy();
  expect(screen.queryByText(/do the thing/)).toBeNull();
  resolveConfig({ environments: { default: { gui_bundle_ok: true } }, read_only: true });
  await vi.waitFor(() => screen.getByText(/do the thing/));
  fireEvent.click(screen.getByText(/do the thing/));
  await vi.advanceTimersByTimeAsync(1500 * 2);
  expect(mocked.startEnv).not.toHaveBeenCalled();
});

it('passes the server playground modes and preferred view to the playground', async () => {
  vi.useFakeTimers();
  happyMocks();
  mocked.config.mockResolvedValue({
    environments: { 'v1.1.0': { gui_bundle_ok: true } }, read_only: true,
    playground_modes: {
      desktop: { label: 'Desktop GUI', available: true },
      tools: { label: 'Tools and state', available: true },
    },
    default_playground_mode: 'desktop',
  });
  render(<App />);
  await vi.waitFor(() => screen.getByText(/do the thing/));
  fireEvent.click(screen.getByText(/do the thing/));
  fireEvent.click(screen.getByText('Playground', { selector: 'button' }));
  expect((screen.getByLabelText('Playground view') as HTMLSelectElement).value).toBe('desktop');
  expect(screen.getByRole('option', { name: 'Tools and state' })).toBeTruthy();
});
