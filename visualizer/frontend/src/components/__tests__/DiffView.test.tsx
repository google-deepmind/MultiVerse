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
 * Regressions: the debug diff must compare values (not just path+op), and
 * must surface its loading error instead of an endless spinner.
 */
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import type { DiffEntry } from '../../types';
import DiffView, { sameEntrySet } from '../DiffView';

afterEach(cleanup);

describe('sameEntrySet (debug diff verdict)', () => {
  const entry = (v: string): DiffEntry => ({
    path: ['svc', 'coll', 'rec'], op: 'changed', old: 'a', new: v,
  });

  it('same path+op but different values is NOT a match', () => {
    expect(sameEntrySet([entry('x')], [entry('y')])).toBe(false);
  });

  it('identical entries match', () => {
    expect(sameEntrySet([entry('x')], [entry('x')])).toBe(true);
  });
});

describe('debug view error display', () => {
  it.each([null, []])('reference snapshots do not claim replay agreement for computed=%j', (computed) => {
    const reason = 'Reference snapshots only; replay was not run.';
    render(
      <DiffView envStatus={{ status: 'done', replay_skipped_reason: reason }}
        computed={computed} reference={[]} debug />,
    );
    expect(screen.getByText(reason)).toBeTruthy();
    expect(screen.queryByText(/Waiting for environment replay/)).toBeNull();
    expect(screen.queryByText(/replay is faithful/)).toBeNull();
    expect(screen.queryByText(/Replay produced no DB changes/)).toBeNull();
  });

  it('shows the load error instead of a spinner', () => {
    render(
      <DiffView
        envStatus={{ status: 'done' }}
        computed={null}
        reference={null}
        loadError="boom"
        debug
      />,
    );
    expect(screen.getByText(/Failed to load diff: boom/)).toBeTruthy();
    expect(screen.queryByText(/Waiting for environment replay/)).toBeNull();
  });

  it('identical diffs report faithful, and a missing reference is stated', () => {
    const e: DiffEntry = { path: ['s', 'c', 'r'], op: 'added', old: null, new: 1 };
    render(
      <DiffView envStatus={{ status: 'done' }} computed={[e]} reference={[e]} debug />,
    );
    expect(screen.getByText(/replay is faithful/)).toBeTruthy();
    cleanup();
    render(
      <DiffView envStatus={{ status: 'done' }} computed={[e]} reference={null} debug />,
    );
    expect(screen.getByText(/has no gold database difference/)).toBeTruthy();
  });
});

describe('default view states and sources', () => {
  const entry: DiffEntry = {
    path: ['zira', 'issues', 'MTR-42'], op: 'changed', old: 'a', new: 'b',
  };

  it('labels the reference source and renders entries', () => {
    render(
      <DiffView envStatus={{ status: 'done' }} computed={null} reference={[entry]} />,
    );
    expect(screen.getByText(/from the verification reference/)).toBeTruthy();
    expect(screen.getByText('MTR-42')).toBeTruthy();
    expect(screen.getByText('Changed')).toBeTruthy();
  });

  it('labels the replay fallback when there is no reference diff', () => {
    render(
      <DiffView envStatus={{ status: 'done' }} computed={[entry]} reference={null} />,
    );
    expect(screen.getByText(/sample has no reference diff/)).toBeTruthy();
  });

  it('stays neutral while loading — no premature source claim', () => {
    render(
      <DiffView envStatus={{ status: 'running' }} computed={null} reference={null} />,
    );
    expect(screen.getByText(/Preparing environment state/)).toBeTruthy();
    expect(screen.queryByText(/no reference diff/)).toBeNull();
  });

  it('shows the env-failure and load-failure errors', () => {
    render(
      <DiffView
        envStatus={{ status: 'error', error: 'No module named gridwell_mail' }}
        computed={null}
        reference={null}
      />,
    );
    expect(screen.getByText(/Environment preparation failed/)).toBeTruthy();
    cleanup();
    render(
      <DiffView
        envStatus={{ status: 'done' }}
        computed={null}
        reference={null}
        loadError="boom"
      />,
    );
    expect(screen.getByText(/Failed to load diff: boom/)).toBeTruthy();
  });

  it('an empty diff says so explicitly', () => {
    render(
      <DiffView envStatus={{ status: 'done' }} computed={null} reference={[]} />,
    );
    expect(screen.getByText(/No DB changes in this sample/)).toBeTruthy();
  });
});
