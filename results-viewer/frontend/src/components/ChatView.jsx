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

function buildChatData(logs) {
  const systemMsgs = logs.filter(entry => entry.type === 'system');
  let conversationMsgs = logs.filter(entry => entry.type !== 'system');

  // Build tool response map
  const toolResponseMap = {};
  const lastEntry = logs[logs.length - 1];
  if (lastEntry && lastEntry.function_calls) {
    for (const fc of lastEntry.function_calls) {
      if (fc.id && fc.response !== undefined) {
        toolResponseMap[fc.id] = fc.response;
      }
    }
  }

  // Deduplicate first two human messages
  if (conversationMsgs.length >= 2) {
    const first = conversationMsgs[0];
    const second = conversationMsgs[1];
    if (first.type === 'human' && second.type === 'human') {
      const firstContent = extractTextContent(first.data?.content).trim();
      const secondContent = extractTextContent(second.data?.content).trim();
      if (secondContent.includes(firstContent) || secondContent.includes('USER_QUERY')) {
        conversationMsgs = conversationMsgs.slice(1);
      }
    }
  }

  return { systemMsgs, conversationMsgs, toolResponseMap };
}

function renderMsgHtml(entry, toolResponseMap) {
  const type = entry.type;
  const data = entry.data || {};
  const content = extractTextContent(data.content).trim();
  const toolCalls = data.tool_calls || [];

  if (!content && toolCalls.length === 0 && type !== 'system') {
    return null;
  }

  const renderedContent = marked.parse(content || '');

  if (type === 'human') {
    return { type: 'human', renderedContent, toolCalls: [] };
  } else if (type === 'ai') {
    return { type: 'ai', renderedContent, toolCalls };
  } else if (type === 'system') {
    return { type: 'system', renderedContent, toolCalls: [] };
  }
  return null;
}

export default function ChatView({ logs }) {
  const containerRef = useRef(null);

  const { systemMsgs, conversationMsgs, toolResponseMap } = buildChatData(logs);
  const allMsgs = [...systemMsgs, ...conversationMsgs];
  const msgData = allMsgs.map(e => renderMsgHtml(e, toolResponseMap)).filter(Boolean);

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
        } else if (msg.type === 'system') {
          return (
            <div key={idx} className="chat-msg msg-system">
              <details>
                <summary>System Prompt</summary>
                <div className="md-content" dangerouslySetInnerHTML={{ __html: msg.renderedContent }} />
              </details>
            </div>
          );
        }
        return null;
      })}
    </div>
  );
}
