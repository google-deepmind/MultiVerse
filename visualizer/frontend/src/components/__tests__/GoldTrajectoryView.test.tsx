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
 * The final response returned by the API must be displayed.
 */
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import type { GoldTrajectory, SampleSummary } from '../../types';

vi.mock('../../api', () => ({
  svcColor: () => '#888',
  svcInitials: (s: string) => s.slice(0, 2),
}));

import GoldTrajectoryView from '../GoldTrajectoryView';

afterEach(cleanup);

const SAMPLE: SampleSummary = {
  id: 's1', task_id: 's1', query: 'do the thing',
  services: ['clock'], step_count: 1, step_kinds: {}, tool_call_count: 0,
  gold_trajectory_count: 1, current_time: null, has_reference_diff: true,
  task_name: null, uploaded_at: 1,
};

it('renders final_response', () => {
  const traj: GoldTrajectory = {
    gold_trajectory_index: 0, gold_trajectory_count: 1,
    final_response: 'THE-FINAL-RESPONSE',
    steps: [{ kind: 'text', index: 0, role: 'USER', content: 'hi' }],
  };
  render(<GoldTrajectoryView sample={SAMPLE} goldTrajectory={traj} />);
  expect(screen.getByText('THE-FINAL-RESPONSE')).toBeTruthy();
});

it('omits the block when the field is empty (the common case)', () => {
  const traj: GoldTrajectory = {
    gold_trajectory_index: 0, gold_trajectory_count: 1,
    final_response: '',
    steps: [{ kind: 'text', index: 0, role: 'USER', content: 'hi' }],
  };
  render(<GoldTrajectoryView sample={SAMPLE} goldTrajectory={traj} />);
  expect(screen.queryByText(/Final response/i)).toBeNull();
});

it('shows a spinner while loading and the error when loading failed', () => {
  render(<GoldTrajectoryView sample={SAMPLE} goldTrajectory={null} />);
  expect(screen.getByText(/Loading the gold trajectory/)).toBeTruthy();
  cleanup();
  render(<GoldTrajectoryView sample={SAMPLE} goldTrajectory={null} error="nope" />);
  expect(screen.getByText(/Failed to load the gold trajectory: nope/)).toBeTruthy();
  expect(screen.queryByText(/Loading the gold trajectory/)).toBeNull();
});

it('replay verdicts are debug-only', () => {
  const traj: GoldTrajectory = {
    gold_trajectory_index: 0, gold_trajectory_count: 1,
    steps: [{
      kind: 'tool_call', index: 1, name: 'clock_create_alarm',
      arguments: {}, replay_status: 'match',
    }],
  };
  render(<GoldTrajectoryView sample={SAMPLE} goldTrajectory={traj} />);
  expect(screen.queryByText(/replay match/)).toBeNull();
  cleanup();
  render(<GoldTrajectoryView sample={SAMPLE} goldTrajectory={traj} debug />);
  expect(screen.getByText(/replay match/)).toBeTruthy();
});
