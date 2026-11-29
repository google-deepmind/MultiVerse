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

import type { DiffEntry, EnvStatus } from '../types';

function fmt(value: unknown): string {
  if (value === null || value === undefined) return '';
  return typeof value === 'object'
    ? JSON.stringify(value, null, 2)
    : String(value);
}

function PathLine({ entry }: { entry: DiffEntry }) {
  return (
    <div className="diff-path">
      {entry.path.map((seg, i) => (
        <span key={i} style={{ display: 'contents' }}>
          {i > 0 && <span className="sep">›</span>}
          <span className="seg">{seg}</span>
        </span>
      ))}
      <span className={`diff-op ${entry.op}`}>
        {entry.op === 'added' ? 'Added' : entry.op === 'removed' ? 'Removed' : 'Changed'}
      </span>
    </div>
  );
}

function EntryBody({ entry }: { entry: DiffEntry }) {
  if (entry.op === 'added') {
    return <div className="diff-record added">{fmt(entry.new)}</div>;
  }
  if (entry.op === 'removed') {
    return <div className="diff-record removed">{fmt(entry.old)}</div>;
  }
  return (
    <div className="diff-cols">
      <div className="diff-record removed" style={{ textDecoration: 'none' }}>
        <span className="side-label">Before</span>
        {fmt(entry.old)}
      </div>
      <div className="diff-record added">
        <span className="side-label">After</span>
        {fmt(entry.new)}
      </div>
    </div>
  );
}

export function sameEntrySet(a: DiffEntry[], b: DiffEntry[]): boolean {
  // Compare path, op AND the old/new values — two diffs that touch the same
  // record but change it to different values are NOT a match.
  const key = (e: DiffEntry) =>
    JSON.stringify([e.path, e.op, e.old ?? null, e.new ?? null]);
  const sa = new Set(a.map(key));
  const sb = new Set(b.map(key));
  return sa.size === sb.size && [...sa].every((k) => sb.has(k));
}

export default function DiffView({
  envStatus, computed, reference, loadError = null, debug = false,
}: {
  envStatus: EnvStatus;
  computed: DiffEntry[] | null;
  reference: DiffEntry[] | null;
  loadError?: string | null;
  debug?: boolean;
}) {
  const replaySkippedReason = envStatus.replay_skipped_reason;
  // A reference-derived snapshot cannot independently verify its own source.
  // Ignore even a stale computed payload when this cache did not run replay.
  const replayComputed = replaySkippedReason ? null : computed;
  // Default view: one pane, the ground truth. The reference diff from the
  // verification config is authoritative; replay-derived entries appear only
  // as a fallback when the sample carries no reference diff.
  if (!debug) {
    const entries = reference ?? replayComputed;
    const fromReference = reference !== null;
    // Only name the source once entries exist; both are null while loading/failed.
    const subhead = !entries
      ? 'final vs. initial'
      : fromReference
        ? 'final vs. initial, from the verification reference'
        : 'derived by replaying the gold trajectory — sample has no reference diff';
    return (
      <div className="diff-left" style={{ borderRight: 'none' }}>
        <div className="diff-pane-head">
          <span className="t">DB changes</span>
          <span className="s">{subhead}</span>
          {entries && (
            <span className="count-chip g">
              {entries.length} change{entries.length === 1 ? '' : 's'}
            </span>
          )}
        </div>
        <div className="diff-body">
          {!entries && loadError && (
            <div className="match-note warn">
              Failed to load diff: {loadError}
            </div>
          )}
          {!entries && !loadError && replaySkippedReason && (
            <div className="empty-note">{replaySkippedReason}</div>
          )}
          {!entries && !loadError && !replaySkippedReason && envStatus.status !== 'error' && (
            <div className="empty-note">
              <span className="spinner" /> Preparing environment state…
            </div>
          )}
          {envStatus.status === 'error' && !entries && (
            <div className="match-note warn">
              Environment preparation failed: {envStatus.error}
            </div>
          )}
          {entries?.length === 0 && (
            <div className="empty-note">No DB changes in this sample.</div>
          )}
          {entries?.map((e, i) => (
            <div key={i}>
              <PathLine entry={e} />
              <EntryBody entry={e} />
            </div>
          ))}
        </div>
      </div>
    );
  }

  // Debug view: replay-computed diff cross-checked against the reference.
  const agreement = replayComputed && reference
    ? sameEntrySet(replayComputed, reference)
    : null;

  return (
    <>
      <div className="diff-left">
        <div className="diff-pane-head">
          <span className="t">Replay-computed diff</span>
          <span className="s">{replaySkippedReason ? 'debug · replay not run' : 'debug · replayed final vs. initial'}</span>
          {replayComputed && (
            <span className="count-chip g">
              {replayComputed.length} change{replayComputed.length === 1 ? '' : 's'}
            </span>
          )}
        </div>
        <div className="diff-body">
          {replaySkippedReason && <div className="empty-note">{replaySkippedReason}</div>}
          {agreement === true && (
            <div className="match-note ok">
              ✓&nbsp; Replay diff matches the reference — replay is faithful.
            </div>
          )}
          {agreement === false && (
            <div className="match-note warn">
              ⚠︎&nbsp; Replay diff differs from the reference — inspect below.
            </div>
          )}
          {!replayComputed && loadError && (
            <div className="match-note warn">
              Failed to load diff: {loadError}
            </div>
          )}
          {!replayComputed && !loadError && !replaySkippedReason && envStatus.status !== 'error' && (
            <div className="empty-note">
              <span className="spinner" /> Waiting for environment replay…
            </div>
          )}
          {envStatus.status === 'error' && (
            <div className="match-note warn">
              Environment preparation failed: {envStatus.error}
            </div>
          )}
          {replayComputed?.length === 0 && (
            <div className="empty-note">Replay produced no DB changes.</div>
          )}
          {replayComputed?.map((e, i) => (
            <div key={i}>
              <PathLine entry={e} />
              <EntryBody entry={e} />
            </div>
          ))}
        </div>
      </div>
      <div className="diff-right">
        <div className="diff-pane-head">
          <span className="t">Reference diff</span>
          <span className="s">from verification config</span>
          {reference && (
            <span className="count-chip b">
              {reference.length} entr{reference.length === 1 ? 'y' : 'ies'}
            </span>
          )}
        </div>
        <div className="diff-body">
          {!reference && (
            <div className="empty-note">
              This sample has no gold database difference.
            </div>
          )}
          {reference?.map((e, i) => (
            <div className="ref-entry" key={i}>
              <PathLine entry={e} />
              <div className="side">Initial</div>
              <div className={`val${e.old == null ? ' missing' : ''}`}>
                {e.old == null ? 'missing' : fmt(e.old)}
              </div>
              <div className="side">Final</div>
              <div className={`val${e.new == null ? ' missing' : ''}`}>
                {e.new == null ? 'missing' : fmt(e.new)}
              </div>
            </div>
          ))}
        </div>
      </div>
    </>
  );
}
