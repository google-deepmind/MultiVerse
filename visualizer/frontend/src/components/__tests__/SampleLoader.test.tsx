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
 * Loader coverage: multi-environment selector (incl. broken-bundle labeling),
 * environment switching, sample selection, and upload error surfacing.
 */
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import type { EnvironmentInfo, SampleSummary } from '../../types';

vi.mock('../../api', () => ({
  api: { uploadSample: vi.fn() },
}));

import { api } from '../../api';
import SampleLoader from '../SampleLoader';

const mocked = api as unknown as Record<string, ReturnType<typeof vi.fn>>;

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

const ENVS: Record<string, EnvironmentInfo> = {
  default: { gui_bundle_ok: true },
  alternate: { gui_bundle_ok: false },
};
const SAMPLE: SampleSummary = {
  id: 's1', task_id: 's1', query: 'do the thing',
  services: ['clock'], step_count: 1, step_kinds: {}, tool_call_count: 0,
  trajectory_count: 1, current_time: null, has_reference_diff: true,
  task_name: null, uploaded_at: 1,
};

function mount(over: Partial<Parameters<typeof SampleLoader>[0]> = {}) {
  const onEnvChange = vi.fn();
  const onLoaded = vi.fn();
  render(
    <SampleLoader
      samples={[SAMPLE]}
      environments={ENVS}
      envName="default"
      onEnvChange={onEnvChange}
      onLoaded={onLoaded}
      refresh={vi.fn()}
      {...over}
    />,
  );
  return { onEnvChange, onLoaded };
}

it('lists every environment and flags a broken bundle', () => {
  mount();
  const select = screen.getByLabelText('Environment') as HTMLSelectElement;
  const labels = Array.from(select.options).map((o) => o.textContent);
  expect(labels).toContain('default');
  expect(labels).toContain('alternate (no GUI bundle)');
});

it('switching the environment fires onEnvChange', () => {
  const { onEnvChange } = mount();
  fireEvent.change(screen.getByLabelText('Environment'), {
    target: { value: 'alternate' },
  });
  expect(onEnvChange).toHaveBeenCalledWith('alternate');
});

it('clicking a recent sample loads it', () => {
  const { onLoaded } = mount();
  fireEvent.click(screen.getByText(/do the thing/));
  expect(onLoaded).toHaveBeenCalledWith(SAMPLE);
});

it('a failed upload shows the server error instead of loading', async () => {
  mocked.uploadSample.mockRejectedValue(new Error('Missing environment_config'));
  const { onLoaded } = mount();
  const file = new File(['{"not":"a sample"}'], 'bad.json', {
    type: 'application/json',
  });
  fireEvent.drop(screen.getByText(/Drop a task sample/).parentElement!, {
    dataTransfer: { files: [file] },
  });
  await waitFor(() =>
    expect(screen.getByText(/Missing environment_config/)).toBeTruthy(),
  );
  expect(onLoaded).not.toHaveBeenCalled();
});

it('browses release tasks with provenance and combined search and setting filters', () => {
  const dataset = {
    repo_id: 'google/MultiVerse', revision: 'v1.1.0', resolved_revision: 'abc123',
    split: 'validation', task_count: 3, counts: { ST: 1, MT: 2 },
    source_url: 'https://huggingface.co/datasets/google/MultiVerse/tree/v1.1.0',
  };
  const task = (id: string, setting: string, query: string): SampleSummary => ({
    ...SAMPLE, id, task_id: id, query,
    dataset: { setting, revision: dataset.revision, split: dataset.split, source_url: dataset.source_url },
  });
  const tasks = [task('st-1', 'ST', 'Find a timer'), task('mt-1', 'MT', 'Find a timer'), task('mt-2', 'MT', 'Check mail')];
  const { onLoaded } = mount({ dataset, readOnly: true, samples: tasks });
  expect(screen.getByText('Validation tasks')).toBeTruthy();
  expect(screen.getByText('Showing 3 of 3 tasks')).toBeTruthy();
  expect(screen.getByText('google/MultiVerse').getAttribute('href')).toBe(dataset.source_url);
  expect(screen.getByText('v1.1.0 · validation')).toBeTruthy();
  expect(screen.queryByLabelText('Environment')).toBeNull();
  expect(document.querySelector('input[type=file]')).toBeNull();

  fireEvent.change(screen.getByLabelText('Search tasks'), { target: { value: 'timer' } });
  fireEvent.change(screen.getByLabelText('Task setting'), { target: { value: 'MT' } });
  expect(screen.getByText('Showing 1 of 3 tasks')).toBeTruthy();
  fireEvent.click(screen.getByText('Find a timer'));
  expect(onLoaded).toHaveBeenCalledWith(tasks[1]);

  fireEvent.change(screen.getByLabelText('Search tasks'), { target: { value: 'missing' } });
  expect(screen.getByText('No tasks match these filters.')).toBeTruthy();
});
