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

import { useState } from 'react';

/** Collapsible JSON tree (port of the results viewer's JsonView idea, TS + hooks). */

function Leaf({ value }: { value: unknown }) {
  if (typeof value === 'string')
    return <span className="jt-str">"{value}"</span>;
  if (typeof value === 'number')
    return <span className="jt-num">{String(value)}</span>;
  if (typeof value === 'boolean')
    return <span className="jt-bool">{String(value)}</span>;
  if (value === null) return <span className="jt-bool">null</span>;
  return <span>{String(value)}</span>;
}

function Node({
  name, value, depth, defaultOpenDepth, highlight,
}: {
  name: string | null;
  value: unknown;
  depth: number;
  defaultOpenDepth: number;
  highlight?: (name: string | null, depth: number) => boolean;
}) {
  const isObj = value !== null && typeof value === 'object';
  const [open, setOpen] = useState(depth < defaultOpenDepth);
  const hl = highlight?.(name, depth) ?? false;

  const label = name !== null && (
    <>
      <span className="jt-key">"{name}"</span>
      <span className="jt-punc">: </span>
    </>
  );

  if (!isObj) {
    return (
      <div className={`jt-row${hl ? ' hl-added' : ''}`}>
        <span className="jt-toggle" />
        {label}
        <Leaf value={value} />
      </div>
    );
  }

  const isArray = Array.isArray(value);
  const entries = isArray
    ? (value as unknown[]).map((v, i) => [String(i), v] as const)
    : Object.entries(value as Record<string, unknown>);
  const braces = isArray ? '[]' : '{}';

  return (
    <div className={hl ? 'hl-added' : undefined}>
      <div className="jt-row">
        <button className="jt-toggle" onClick={() => setOpen(!open)}>
          {open ? '▾' : '▸'}
        </button>
        {label}
        <span className="jt-punc">{braces[0]}</span>
        {!open && (
          <span className="jt-collapsed-hint" onClick={() => setOpen(true)}>
            {' '}… {entries.length} {isArray ? 'items' : 'keys'}{' '}
            <span className="jt-punc">{braces[1]}</span>
          </span>
        )}
      </div>
      {open && (
        <>
          <div className="jt-children">
            {entries.map(([k, v]) => (
              <Node
                key={k}
                name={isArray ? null : k}
                value={v}
                depth={depth + 1}
                defaultOpenDepth={defaultOpenDepth}
                highlight={highlight}
              />
            ))}
          </div>
          <div className="jt-row">
            <span className="jt-toggle" />
            <span className="jt-punc">{braces[1]}</span>
          </div>
        </>
      )}
    </div>
  );
}

export default function JsonTree({
  value, defaultOpenDepth = 2, highlight,
}: {
  value: unknown;
  defaultOpenDepth?: number;
  highlight?: (name: string | null, depth: number) => boolean;
}) {
  return (
    <div className="jt">
      <Node
        name={null}
        value={value}
        depth={0}
        defaultOpenDepth={defaultOpenDepth}
        highlight={highlight}
      />
    </div>
  );
}
