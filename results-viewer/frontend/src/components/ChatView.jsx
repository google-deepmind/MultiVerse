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
import { extractTextContent } from '../utils.js';
import { chatEntries } from '../chatEntries.js';

// The last entry of a trajectory is the run's summary; it carries the
// response of every tool call.
function buildToolResponseMap(logs) {
  const toolResponseMap = {};
  const lastEntry = logs[logs.length - 1];
  if (lastEntry && lastEntry.tool_call_results) {
    for (const fc of lastEntry.tool_call_results) {
      if (fc.id && fc.response !== undefined) {
        toolResponseMap[fc.id] = fc.response;
      }
    }
  }
  return toolResponseMap;
}

function renderMsgHtml({ kind, entry, text }) {
  // The reason a run stopped is an error string, shown as plain text.
  if (kind === 'run_aborted') return { type: kind, text };

  const data = entry.data || {};
  const content = extractTextContent(data.content).trim();
  const toolCalls = kind === 'ai' ? (data.tool_calls || []) : [];
  const isSystem = kind === 'system_prompt' || kind === 'system_note';

  if (!content && toolCalls.length === 0 && !isSystem) {
    return null;
  }

  // `breaks` keeps every line break of the text. Without it markdown joins
  // the lines of a paragraph, and a prompt that lists one instruction per
  // line reads as one run of text that the model never saw.
  return { type: kind, renderedContent: marked.parse(content || '', { breaks: true }), toolCalls };
}

export default function ChatView({ logs }) {
  const containerRef = useRef(null);

  // Entries stay in the order the run recorded them.
  const toolResponseMap = buildToolResponseMap(logs);
  const msgData = chatEntries(logs).map(renderMsgHtml).filter(Boolean);

  // Apply tool responses via textContent (XSS safe) and Prism highlighting
  useEffect(() => {
    if (!containerRef.current) return;
    const container = containerRef.current;

    // Apply tool responses via textContent
    for (const [id, response] of Object.entries(toolResponseMap)) {
      const el = container.querySelector(`#tool-resp-${id}`);
      if (el) {
        el.textContent = typeof response === 'string'
          ? response
          : JSON.stringify(response, null, 2);
      }
    }

    // Prism highlight
    container.querySelectorAll('pre code').forEach(block => {
      if (!block.className && !block.parentElement.className) {
        block.classList.add('language-json');
      }
      if (window.Prism) window.Prism.highlightElement(block);
    });
  });

  return (
    <div ref={containerRef}>
      {msgData.map((msg, idx) => {
        if (msg.type === 'human') {
          return (
            <div key={idx} className="chat-msg msg-user">
              <div className="md-content" dangerouslySetInnerHTML={{ __html: msg.renderedContent }} />
            </div>
          );
        } else if (msg.type === 'hint') {
          // Given to the agent by the annotator who guided the gold
          // trajectory; not a message of the user.
          return (
            <div key={idx} className="chat-msg msg-hint" role="note">
              <div className="msg-hint-label">Annotator hint</div>
              <div className="md-content" dangerouslySetInnerHTML={{ __html: msg.renderedContent }} />
            </div>
          );
        } else if (msg.type === 'ai') {
          return (
            <div key={idx} className="chat-msg msg-model">
              <div className="md-content" dangerouslySetInnerHTML={{ __html: msg.renderedContent }} />
              {msg.toolCalls.map((tc, tcIdx) => {
                const response = tc.id ? toolResponseMap[tc.id] : undefined;
                const responseId = response !== undefined ? `tool-resp-${tc.id}` : null;
                return (
                  <div key={tcIdx} className="tool-call">
                    <div className="tool-header">
                      <span className="tool-name">🛠 {tc.name}</span>
                    </div>
                    <pre className="tool-args">{JSON.stringify(tc.args, null, 2)}</pre>
                    {responseId && (
                      <details className="tool-response-section">
                        <summary className="tool-response-header">Response</summary>
                        <pre className="tool-response" id={responseId}></pre>
                      </details>
                    )}
                  </div>
                );
              })}
            </div>
          );
        } else if (msg.type === 'system_prompt') {
          return (
            <div key={idx} className="chat-msg msg-system">
              <details>
                <summary>System Prompt</summary>
                <div className="md-content" dangerouslySetInnerHTML={{ __html: msg.renderedContent }} />
              </details>
            </div>
          );
        } else if (msg.type === 'system_note') {
          return (
            <div key={idx} className="chat-msg msg-system">
              <details open>
                <summary>System message</summary>
                <div className="md-content" dangerouslySetInnerHTML={{ __html: msg.renderedContent }} />
              </details>
            </div>
          );
        } else if (msg.type === 'run_aborted') {
          return (
            <div key={idx} className="chat-msg msg-run-aborted" role="note">
              <div className="msg-run-aborted-label">Run aborted here</div>
              <div className="msg-run-aborted-reason">{msg.text || 'No reason was recorded.'}</div>
            </div>
          );
        }
        return null;
      })}
    </div>
  );
}
