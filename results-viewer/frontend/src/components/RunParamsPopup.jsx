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

import React, { useEffect, useRef } from 'react';

// Shows the run parameters for one eval: the re-runnable `multiverse eval` command,
// when it ran, the action models, and the full launch history. Fed from the
// eval's run_metadata.json (evals_meta); an eval directory without that file
// renders an explicit "not recorded" note rather than guessing.
export default function RunParamsPopup({ evalName, color, meta, position, onClose }) {
  const ref = useRef(null);

  // Clamp to viewport after first paint.
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const rect = el.getBoundingClientRect();
    if (rect.right > window.innerWidth) {
      el.style.left = `${Math.max(8, window.innerWidth - rect.width - 12)}px`;
    }
    if (rect.bottom > window.innerHeight) {
      el.style.top = `${Math.max(8, window.innerHeight - rect.height - 12)}px`;
    }
  });

  // Close on outside click / Escape.
  useEffect(() => {
    const timer = setTimeout(() => {
      function onDown(e) {
        if (ref.current && !ref.current.contains(e.target)) onClose();
      }
      document.addEventListener('mousedown', onDown);
      ref._cleanup = () => document.removeEventListener('mousedown', onDown);
    }, 0);
    function onKey(e) { if (e.key === 'Escape') onClose(); }
    document.addEventListener('keydown', onKey);
    return () => {
      clearTimeout(timer);
      document.removeEventListener('keydown', onKey);
      if (ref._cleanup) ref._cleanup();
    };
  }, [onClose]);

  const runs = (meta && meta.runs) || [];

  return (
    <div
      ref={ref}
      className="run-params-popup"
      style={{ position: 'fixed', top: position.top, left: position.left }}
    >
      <div className="run-params-header">
        <span className="run-params-title">
          <span className="eval-badge" style={{ background: color }}>{evalName}</span>
          {' '}run parameters
        </span>
        <span className="run-params-close" onClick={onClose}>✕</span>
      </div>

      {!meta ? (
        <div className="run-params-empty">
          No run metadata recorded for this eval.
        </div>
      ) : (
        <div className="run-params-body">
          {meta.command && (
            <div className="run-params-field">
              <div className="run-params-label">Command</div>
              <pre className="run-params-command">{meta.command}</pre>
            </div>
          )}
          {meta.timestamp && (
            <div className="run-params-field">
              <div className="run-params-label">Last run</div>
              <div className="run-params-value">{meta.timestamp}</div>
            </div>
          )}
          {Array.isArray(meta.action_models) && meta.action_models.length > 0 && (
            <div className="run-params-field">
              <div className="run-params-label">Action models</div>
              <div className="run-params-value">{meta.action_models.join(', ')}</div>
            </div>
          )}
          {runs.length > 1 && (
            <div className="run-params-field">
              <div className="run-params-label">Launch history ({runs.length})</div>
              <ol className="run-params-history">
                {runs.map((r, i) => (
                  <li key={i}>
                    <div className="run-params-history-time">{r.timestamp}</div>
                    <pre className="run-params-command">{r.command || r.runner_command}</pre>
                  </li>
                ))}
              </ol>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
