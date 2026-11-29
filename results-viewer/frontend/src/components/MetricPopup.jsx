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
import { marked } from 'marked';

export default function MetricPopup({ title, text, position, sampleId, model, failingLine, referenceFinalAnswer, applicableInstructionRubrics, votes, representerVoterId, onClose }) {
  const popupRef = useRef(null);

  useEffect(() => {
    // Clamp to viewport after render
    if (popupRef.current) {
      const popup = popupRef.current;
      const popupRect = popup.getBoundingClientRect();
      if (popupRect.right > window.innerWidth) {
        popup.style.left = `${window.innerWidth - popupRect.width - 20}px`;
      }
      if (popupRect.bottom > window.innerHeight) {
        popup.style.top = `${position.top - popupRect.height - 10}px`;
      }
    }
  });

  useEffect(() => {
    const timer = setTimeout(() => {
      function handleClick(e) {
        if (popupRef.current && !popupRef.current.contains(e.target)) {
          onClose();
          document.removeEventListener('click', handleClick);
        }
      }
      document.addEventListener('click', handleClick);
      return () => document.removeEventListener('click', handleClick);
    }, 0);
    return () => clearTimeout(timer);
  }, [onClose]);

  let href = null;
  let linkText = null;
  if (title === 'Assertion' && sampleId) {
    href = `/assertion-code/${encodeURIComponent(sampleId)}?model=${encodeURIComponent(model || '')}`;
    if (failingLine && failingLine !== 'None') {
      href += `&line=${failingLine}`;
    }
    linkText = 'View assertion code';
  } else if (title === 'DB State' && sampleId) {
    href = `/db-diff/${encodeURIComponent(sampleId)}?model=${encodeURIComponent(model || '')}`;
    linkText = 'View 3-way DB diff';
  }

  return (
    <div
      ref={popupRef}
      className="metric-popup"
      style={{ position: 'fixed', top: position.top, left: position.left }}
    >
      <div className="metric-popup-header">
        <strong>{title} Details</strong>
        <span style={{ cursor: 'pointer' }} onClick={e => { e.stopPropagation(); onClose(); }}>✕</span>
      </div>
      <div className="metric-popup-content">
        {votes && votes.length > 0 && representerVoterId != null && (
          <div className="vote-rationale-source">
            Rationale from vote {representerVoterId} (majority verdict):
          </div>
        )}
        {text}
        {votes && votes.length > 0 && (
          <>
            <hr style={{ margin: '0.75rem 0', border: 0, borderTop: '1px solid #ccc' }} />
            <div style={{ fontWeight: 'bold', marginBottom: '0.25rem' }}>
              Verifier votes ({votes.length} passes)
            </div>
            {votes.map(v => (
              <details key={v.voter_id} className="vote-details">
                <summary>
                  <span style={{ color: v.verdict ? 'var(--success)' : 'var(--failure)', fontWeight: 'bold' }}>
                    {v.verdict ? '✓' : '✗'}
                  </span>
                  {' '}Vote {v.voter_id}
                  {v.voter_id === representerVoterId && (
                    <span className="vote-canonical-tag"> · rationale shown above</span>
                  )}
                </summary>
                <div className="vote-rationale">
                  {v.output_text && String(v.output_text).trim() !== ''
                    ? v.output_text
                    : '(no verifier commentary)'}
                </div>
              </details>
            ))}
          </>
        )}
        {href && (
          <>
            <br />
            <a href={href} target="_blank" rel="noreferrer" className="assertion-code-link">
              {linkText}
            </a>
          </>
        )}
        {referenceFinalAnswer && referenceFinalAnswer.trim() && (
          <>
            <hr style={{ margin: '0.75rem 0', border: 0, borderTop: '1px solid #ccc' }} />
            <div style={{ fontWeight: 'bold', marginBottom: '0.25rem' }}>Gold final answer</div>
            <div
              className="md-content"
              dangerouslySetInnerHTML={{ __html: marked.parse(referenceFinalAnswer) }}
            />
          </>
        )}
        {applicableInstructionRubrics && applicableInstructionRubrics.length > 0 && (
          <>
            <hr style={{ margin: '0.75rem 0', border: 0, borderTop: '1px solid #ccc' }} />
            <div style={{ fontWeight: 'bold', marginBottom: '0.25rem' }}>Applicable instruction rubrics</div>
            <ul style={{ margin: '0.25rem 0', paddingLeft: '1.25rem', fontFamily: 'sans-serif' }}>
              {applicableInstructionRubrics.map((group, gi) => (
                <li key={gi} style={{ marginBottom: '0.5rem' }}>
                  <div>{group.instruction}</div>
                  <ul style={{ margin: '0.25rem 0', paddingLeft: '1.25rem' }}>
                    {group.rubrics.map((r, ri) => (
                      <li key={ri}>
                        <span>{r.rubric}</span>
                        {r.rubric_verifier && (
                          <span style={{ marginLeft: '0.5rem', color: 'var(--muted-color)', fontSize: '0.85em' }}>
                            [{r.rubric_verifier}]
                          </span>
                        )}
                      </li>
                    ))}
                  </ul>
                </li>
              ))}
            </ul>
          </>
        )}
      </div>
    </div>
  );
}
