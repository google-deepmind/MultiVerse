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
import { svcColor, svcInitials } from '../api';
import type { GoldTrajectory, SampleSummary, Step } from '../types';
import JsonTree from './JsonTree';

function fmtSimTime(iso: string | null): string | null {
  if (!iso) return null;
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString(undefined, {
    month: 'short', day: 'numeric', year: 'numeric',
    hour: 'numeric', minute: '2-digit',
  });
}

const REPLAY_LABEL: Record<string, string> = {
  match: 'replay match',
  diverged: 'replay diverged',
  error: 'replay error',
  unknown_tool: 'tool not found',
  no_recorded: 'no recorded result',
};

function splitToolName(name: string, services: string[]) {
  for (const svc of [...services].sort((a, b) => b.length - a.length)) {
    if (name.startsWith(svc + '_')) {
      return { toolset: svc + '_', fn: name.slice(svc.length + 1) };
    }
  }
  return { toolset: '', fn: name };
}

function ThoughtCard({ step }: { step: Step }) {
  const [open, setOpen] = useState(false);
  return (
    <button
      className={`thought-card${open ? ' open' : ''}`}
      onClick={() => setOpen(!open)}
    >
      <div className="role-line">
        <span className="role-badge">
          <span className="chev">▸</span> Thought
        </span>
        <span className="step-idx">{String(step.index).padStart(2, '0')}</span>
      </div>
      <div className="preview">{step.content}</div>
    </button>
  );
}

function TextCard({ step, isFinal }: { step: Step; isFinal: boolean }) {
  const isUser = step.role === 'USER';
  const cls = isUser ? ' user' : isFinal ? ' final' : '';
  const label = isUser ? 'User'
    : isFinal ? 'Final response'
    : step.role === 'AGENT' ? 'Assistant' : 'Message';
  return (
    <div className={`text-card${cls}`}>
      <div className="role-line">
        <span className="role-badge">{label}</span>
        <span className="step-idx">{String(step.index).padStart(2, '0')}</span>
      </div>
      <div className="body">{step.content}</div>
    </div>
  );
}

function SystemCard({ step }: { step: Step }) {
  const [open, setOpen] = useState(false);
  return (
    <button
      className={`thought-card${open ? ' open' : ''}`}
      style={{ background: 'var(--recessed)', borderColor: 'var(--hairline)' }}
      onClick={() => setOpen(!open)}
    >
      <div className="role-line">
        <span className="role-badge" style={{ color: 'var(--ink-2)' }}>
          <span className="chev" style={{ color: 'var(--ink-3)' }}>▸</span>{' '}
          System prompt
        </span>
        <span className="step-idx">{String(step.index).padStart(2, '0')}</span>
      </div>
      <div className="preview">{step.content}</div>
    </button>
  );
}

function ArgsGrid({ args }: { args: Record<string, unknown> }) {
  const entries = Object.entries(args ?? {});
  if (entries.length === 0) {
    return (
      <div className="args-grid">
        <span className="none">— no arguments</span>
        <span />
      </div>
    );
  }
  return (
    <div className="args-grid">
      {entries.map(([k, v]) => (
        <span key={`k-${k}`} style={{ display: 'contents' }}>
          <span className="k">{k}</span>
          <span className={`v${typeof v === 'string' ? ' str' : ''}`}>
            {typeof v === 'string' ? `"${v}"` : JSON.stringify(v)}
          </span>
        </span>
      ))}
    </div>
  );
}

function ToolCallCard({
  step, services, debug,
}: { step: Step; services: string[]; debug: boolean }) {
  const { toolset, fn } = splitToolName(step.name ?? '', services);
  // Replay is a background verification mechanism; its per-step verdicts are
  // debug-only so the default UI doesn't suggest the gold trajectory itself is
  // being judged.
  const status = debug ? step.replay_status : undefined;
  return (
    <div className="call-capsule">
      <div className="call-head">
        <span className="fn">
          <span className="toolset">{toolset}</span>
          {fn}
        </span>
        {status && (
          <>
            <span className="replay-label" title={step.replay_error}>
              {REPLAY_LABEL[status] ?? status}
            </span>
            <span className={`replay-dot ${status}`} />
          </>
        )}
      </div>
      <div className="call-section">
        <div className="call-section-label">
          Arguments <span className="lig" />
        </div>
        <ArgsGrid args={step.arguments ?? {}} />
      </div>
      {step.result !== null && step.result !== undefined && (
        <div className="call-section">
          <div className="call-section-label">
            Result <span className="lig" />
          </div>
          <div className="result-wrap">
            <div className="result-block">
              {typeof step.result === 'object' ? (
                <JsonTree value={step.result} defaultOpenDepth={2} />
              ) : (
                String(step.result)
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

function nodeFor(step: Step, isFinal: boolean) {
  if (isFinal) return ['n-final', '✓'];
  switch (step.kind) {
    case 'thought': return ['n-thought', '✳'];
    case 'tool_call':
    case 'tool_response': return ['n-call', '▸'];
    case 'code': return ['n-code', '‹›'];
    default: return ['n-text', '◆'];
  }
}

export default function GoldTrajectoryView({
  sample, goldTrajectory, error = null, debug = false,
}: {
  sample: SampleSummary;
  goldTrajectory: GoldTrajectory | null;
  error?: string | null;
  debug?: boolean;
}) {
  if (!goldTrajectory) {
    return error ? (
      <div className="empty-note">Failed to load the gold trajectory: {error}</div>
    ) : (
      <div className="empty-note">
        <span className="spinner" /> Loading the gold trajectory…
      </div>
    );
  }
  const steps = goldTrajectory.steps;
  const lastAssistantText = [...steps]
    .reverse()
    .find((s) => s.kind === 'text' && s.role !== 'USER' && s.role !== 'SYSTEM');

  return (
    <div className="traj-scroll">
      <div className="traj-col">
        <div className="task-brief">
          <div className="eyebrow">User query</div>
          <div className="query">{sample.query}</div>
          <div className="facts">
            <span className="fact"><b>{sample.step_count}</b> steps</span>
            {sample.tool_call_count != null && <span className="fact"><b>{sample.tool_call_count}</b> tool calls</span>}
            {sample.current_time && (
              <span className="fact">
                Sim time <b>{fmtSimTime(sample.current_time)}</b>
              </span>
            )}
            <span className="fact">
              <span className="svc-dots">
                {sample.services.map((s) => (
                  <span
                    key={s}
                    className="svc-dot"
                    title={s}
                    style={{ background: svcColor(s, sample.services) }}
                  >
                    {svcInitials(s)}
                  </span>
                ))}
              </span>
            </span>
          </div>
        </div>

        <div className="timeline">
          {steps.map((step) => {
            const isFinal = step === lastAssistantText;
            const [nodeCls, glyph] = nodeFor(step, isFinal);
            return (
              <div className="step" key={step.index}>
                <div className={`step-node ${nodeCls}`}>{glyph}</div>
                {step.kind === 'thought' && <ThoughtCard step={step} />}
                {step.kind === 'text' && step.role === 'SYSTEM' && (
                  <SystemCard step={step} />
                )}
                {step.kind === 'text' && step.role !== 'SYSTEM' && (
                  <TextCard step={step} isFinal={isFinal} />
                )}
                {step.kind === 'code' && (
                  <div className="code-card">
                    <div className="role-line">
                      <span className="role-badge">Code</span>
                      <span className="step-idx">
                        {String(step.index).padStart(2, '0')}
                      </span>
                    </div>
                    <pre>{step.code}</pre>
                    {step.code_output && <pre>{step.code_output}</pre>}
                  </div>
                )}
                {(step.kind === 'tool_call' || step.kind === 'tool_response') && (
                  <ToolCallCard
                    step={step}
                    services={sample.services}
                    debug={debug}
                  />
                )}
              </div>
            );
          })}
        </div>

        {goldTrajectory.final_response && (
          <div className="text-card final">
            <div className="role-line">
              <span className="role-badge">Final response</span>
            </div>
            <div className="body">{goldTrajectory.final_response}</div>
          </div>
        )}
      </div>
    </div>
  );
}
