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
 * Regressions for safe startup, shutdown, and state switching.
 */
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { Playground, PlaygroundMode, PlaygroundModes, SampleSummary } from '../../types';

vi.mock('../../api', () => ({
  api: {
    playgrounds: vi.fn(),
    spawnPlayground: vi.fn(),
    pushPlayground: vi.fn(),
    stopPlayground: vi.fn(),
    heartbeat: vi.fn(),
  },
}));

import { api } from '../../api';
import PlaygroundView from '../PlaygroundView';

const mocked = api as unknown as Record<string, ReturnType<typeof vi.fn>>;

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.clearAllMocks();
});

const SAMPLE: SampleSummary = {
  id: 's1', task_id: 's1', query: 'do the thing',
  services: ['clock'], step_count: 1, step_kinds: {}, tool_call_count: 0,
  gold_trajectory_count: 1, current_time: null, has_reference_diff: true,
  task_name: null, uploaded_at: 1,
};

const inst = (over: Partial<Playground>): Playground => ({
  id: 'x', sample_id: 's1', environment: 'default', variant: 'initial',
  url: '/pg/x/', services: ['clock'], ...over,
});

describe('safe instance selection', () => {
  it('does not adopt an unverified running instance', () => {
    render(
      <PlaygroundView
        sample={SAMPLE}
        envStatus={{ status: 'done' }}
        environment="default"
      />,
    );
    expect(mocked.playgrounds).not.toHaveBeenCalled();
    expect(screen.getByText('Start playground')).toBeTruthy();
  });
});

describe('spawn and stop', () => {
  it('a failed spawn shows the error and lets you retry', async () => {
    mocked.playgrounds.mockResolvedValue([]);
    mocked.spawnPlayground.mockRejectedValue(
      new Error('GUI bundle at /x is incomplete'),
    );
    render(
      <PlaygroundView
        sample={SAMPLE}
        envStatus={{ status: 'done' }}
        environment="default"
      />,
    );
    fireEvent.click(screen.getByText('Start playground'));
    await waitFor(() =>
      expect(screen.getByText(/GUI bundle at \/x is incomplete/)).toBeTruthy(),
    );
    expect(screen.getByText('Start playground')).toBeTruthy(); // retry offered
  });

  it('the start button waits for the environment', () => {
    mocked.playgrounds.mockResolvedValue([]);
    render(
      <PlaygroundView
        sample={SAMPLE}
        envStatus={{ status: 'running' }}
        environment="default"
      />,
    );
    const btn = screen.getByText(/Waiting for environment/) as HTMLButtonElement;
    expect(btn.disabled).toBe(true);
  });

  it('stop tears down and returns to Start', async () => {
    mocked.spawnPlayground.mockResolvedValue(
      inst({ id: 'live', url: '/pg/live/' }),
    );
    mocked.stopPlayground.mockResolvedValue({});
    render(
      <PlaygroundView
        sample={SAMPLE}
        envStatus={{ status: 'done' }}
        environment="default"
      />,
    );
    fireEvent.click(screen.getByText('Start playground'));
    await waitFor(() => screen.getByText('Stop'));
    fireEvent.click(screen.getByText('Stop'));
    await waitFor(() => screen.getByText('Start playground'));
    expect(mocked.stopPlayground).toHaveBeenCalledWith('live');
    expect(screen.getByText(/Playground not running/)).toBeTruthy();
  });
});

describe('variant switch', () => {
  it('relabels and confirms after a SUCCESSFUL push', async () => {
    mocked.playgrounds.mockResolvedValue([]);
    mocked.spawnPlayground.mockResolvedValue(inst({ id: 'live', url: '/pg/live/' }));
    mocked.pushPlayground.mockResolvedValue({});
    render(
      <PlaygroundView
        sample={SAMPLE}
        envStatus={{ status: 'done' }}
        environment="default"
      />,
    );
    fireEvent.click(screen.getByText('Start playground'));
    await waitFor(() => screen.getByText('Stop'));
    fireEvent.click(screen.getByText('Final state'));
    await waitFor(() =>
      expect(screen.getByText('Final state').className).toContain('active'),
    );
    expect(screen.getByText(/State loaded/)).toBeTruthy();
    expect(mocked.pushPlayground).toHaveBeenCalledWith('live', 's1', 'final', 'default', 'tools');
  });

  it('does not relabel the variant when the state push fails', async () => {
    mocked.playgrounds.mockResolvedValue([]);
    mocked.spawnPlayground.mockResolvedValue(inst({ id: 'live', url: '/pg/live/' }));
    mocked.pushPlayground.mockRejectedValue(new Error('push failed'));

    render(
      <PlaygroundView
        sample={SAMPLE}
        envStatus={{ status: 'done' }}
        environment="default"
      />,
    );
    fireEvent.click(screen.getByText('Start playground'));
    await waitFor(() => screen.getByText('Stop'));

    fireEvent.click(screen.getByText('Final state'));
    await waitFor(() => screen.getByText(/push failed/));

    expect(screen.getByText('Initial state').className).toContain('active');
    expect(screen.getByText('Final state').className).not.toContain('active');
  });
});

describe('read-only snapshots', () => {
  it('switches between separate cached viewers without writing or stopping', async () => {
    mocked.spawnPlayground.mockImplementation((_id: string, variant: 'initial' | 'final') =>
      Promise.resolve(inst({ id: variant, variant, url: `/pg/${variant}/` })),
    );
    render(<PlaygroundView sample={SAMPLE} envStatus={{ status: 'done' }} environment="v1.1.0" readOnly />);
    fireEvent.click(screen.getByText('Start playground'));
    await waitFor(() => expect(screen.getByTitle('Playground').getAttribute('src')).toBe('/pg/initial/'));
    expect(screen.queryByText('Stop')).toBeNull();
    expect(screen.queryByText('Reload DB state')).toBeNull();

    fireEvent.click(screen.getByText('Final state'));
    await waitFor(() => expect(screen.getByTitle('Playground').getAttribute('src')).toBe('/pg/final/'));
    expect(screen.getByText('Final state').className).toContain('active');
    fireEvent.click(screen.getByText('Initial state'));
    await waitFor(() => expect(screen.getByTitle('Playground').getAttribute('src')).toBe('/pg/initial/'));
    expect(mocked.spawnPlayground).toHaveBeenCalledWith('s1', 'final', 'v1.1.0', 'tools');
    expect(mocked.pushPlayground).not.toHaveBeenCalled();
    expect(mocked.stopPlayground).not.toHaveBeenCalled();
  });

  it('keeps the visible snapshot when selecting another cached viewer fails', async () => {
    mocked.spawnPlayground.mockResolvedValueOnce(inst({ url: '/pg/initial/' }))
      .mockRejectedValueOnce(new Error('Snapshot unavailable'));
    render(<PlaygroundView sample={SAMPLE} envStatus={{ status: 'done' }} readOnly />);
    fireEvent.click(screen.getByText('Start playground'));
    await waitFor(() => screen.getByTitle('Playground'));
    fireEvent.click(screen.getByText('Final state'));
    await waitFor(() => screen.getByText('Snapshot unavailable'));
    expect(screen.getByTitle('Playground').getAttribute('src')).toBe('/pg/initial/');
    expect(screen.getByText('Initial state').className).toContain('active');
    expect(mocked.pushPlayground).not.toHaveBeenCalled();
  });
});

const MODES: PlaygroundModes = {
  desktop: { label: 'Desktop GUI', available: true },
  tools: { label: 'Tools and state', available: true },
};

describe('playground modes', () => {
  it('starts with desktop when available and preserves mode across snapshot switches', async () => {
    mocked.spawnPlayground.mockImplementation((_id: string, variant: 'initial' | 'final', _env: string, mode: PlaygroundMode) =>
      Promise.resolve(inst({ id: `${mode}-${variant}`, variant, view_mode: mode, url: `/pg/${mode}-${variant}/` })),
    );
    render(<PlaygroundView sample={SAMPLE} envStatus={{ status: 'done' }}
      environment="v1.1.0" readOnly modes={MODES} defaultMode="desktop" />);
    expect((screen.getByLabelText('Playground view') as HTMLSelectElement).value).toBe('desktop');
    fireEvent.click(screen.getByText('Start playground'));
    await waitFor(() => expect(screen.getByTitle('Playground').getAttribute('src')).toBe('/pg/desktop-initial/'));
    fireEvent.click(screen.getByText('Final state'));
    await waitFor(() => expect(screen.getByTitle('Playground').getAttribute('src')).toBe('/pg/desktop-final/'));
    fireEvent.change(screen.getByLabelText('Playground view'), { target: { value: 'tools' } });
    await waitFor(() => expect(screen.getByTitle('Playground').getAttribute('src')).toBe('/pg/tools-final/'));
    expect(screen.getByText('Final state').className).toContain('active');
    fireEvent.change(screen.getByLabelText('Playground view'), { target: { value: 'desktop' } });
    await waitFor(() => expect(screen.getByTitle('Playground').getAttribute('src')).toBe('/pg/desktop-final/'));
    expect(mocked.spawnPlayground).toHaveBeenCalledWith('s1', 'final', 'v1.1.0', 'tools');
    expect(mocked.pushPlayground).not.toHaveBeenCalled();
    expect(mocked.stopPlayground).not.toHaveBeenCalled();
  });

  it('uses a separate instance when editable sessions switch UI modes', async () => {
    mocked.spawnPlayground.mockResolvedValueOnce(inst({ url: '/pg/desktop/' }))
      .mockResolvedValueOnce(inst({ url: '/pg/tools/' }));
    render(<PlaygroundView sample={SAMPLE} envStatus={{ status: 'done' }}
      environment="default" modes={MODES} />);
    fireEvent.click(screen.getByText('Start playground'));
    await waitFor(() => screen.getByTitle('Playground'));
    fireEvent.change(screen.getByLabelText('Playground view'), { target: { value: 'tools' } });
    await waitFor(() => expect(screen.getByTitle('Playground').getAttribute('src')).toBe('/pg/tools/'));
    expect(mocked.spawnPlayground).toHaveBeenLastCalledWith('s1', 'initial', 'default', 'tools');
    expect(mocked.pushPlayground).not.toHaveBeenCalled();
  });

  it('keeps the old mode and viewer if a mode switch fails', async () => {
    mocked.spawnPlayground.mockResolvedValueOnce(inst({ url: '/pg/desktop/' }))
      .mockRejectedValueOnce(new Error('Tools viewer unavailable'));
    render(<PlaygroundView sample={SAMPLE} envStatus={{ status: 'done' }} modes={MODES} readOnly />);
    fireEvent.click(screen.getByText('Start playground'));
    await waitFor(() => screen.getByTitle('Playground'));
    fireEvent.change(screen.getByLabelText('Playground view'), { target: { value: 'tools' } });
    await waitFor(() => screen.getByText('Tools viewer unavailable'));
    expect((screen.getByLabelText('Playground view') as HTMLSelectElement).value).toBe('desktop');
    expect(screen.getByTitle('Playground').getAttribute('src')).toBe('/pg/desktop/');
  });

  it('blocks concurrent mode and state requests while a switch is pending', async () => {
    let resolveSwitch!: (value: Playground) => void;
    mocked.spawnPlayground.mockResolvedValueOnce(inst({ url: '/pg/desktop/' }))
      .mockImplementationOnce(() => new Promise((resolve) => { resolveSwitch = resolve; }));
    render(<PlaygroundView sample={SAMPLE} envStatus={{ status: 'done' }} modes={MODES} readOnly />);
    fireEvent.click(screen.getByText('Start playground'));
    await waitFor(() => screen.getByTitle('Playground'));
    fireEvent.change(screen.getByLabelText('Playground view'), { target: { value: 'tools' } });
    expect((screen.getByLabelText('Playground view') as HTMLSelectElement).disabled).toBe(true);
    fireEvent.click(screen.getByText('Final state'));
    fireEvent.change(screen.getByLabelText('Playground view'), { target: { value: 'desktop' } });
    expect(mocked.spawnPlayground).toHaveBeenCalledTimes(2);
    expect(screen.getByTitle('Playground').getAttribute('src')).toBe('/pg/desktop/');
    resolveSwitch(inst({ url: '/pg/tools/', view_mode: 'tools' }));
    await waitFor(() => expect(screen.getByTitle('Playground').getAttribute('src')).toBe('/pg/tools/'));
    expect(screen.getByText('Initial state').className).toContain('active');
  });

  it('falls back to tools when the configured desktop mode is unavailable', () => {
    render(<PlaygroundView sample={SAMPLE} envStatus={{ status: 'done' }} defaultMode="desktop"
      modes={{ ...MODES, desktop: { label: 'Desktop GUI', available: false } }} />);
    expect((screen.getByLabelText('Playground view') as HTMLSelectElement).value).toBe('tools');
    expect((screen.getByRole('option', { name: 'Desktop GUI (unavailable)' }) as HTMLOptionElement).disabled).toBe(true);
  });
});
