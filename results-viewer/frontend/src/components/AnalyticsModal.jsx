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

import React, { useEffect, useMemo, useRef, useState } from 'react';
import { summarize } from './analytics/summary.js';
import { getTerminationReason, TERMINATION_BADGE } from '../constants.js';
import '../analytics.css';

const number = value => Number(value || 0).toLocaleString();
const percent = value => value == null ? '—' : `${(value * 100).toFixed(1)}%`;
const metric = value => value == null ? '—' : value.toLocaleString(undefined, { maximumFractionDigits: 1 });
const GROUPS = [
  { key: 'allPass', label: 'All pass', tone: 'pass' },
  { key: 'mixed', label: 'Mixed outcomes', tone: 'mixed' },
  { key: 'allFail', label: 'All fail', tone: 'fail' },
];

function Panel({ title, description, children, className = '' }) {
  return <section className={`insight-panel ${className}`}><div className="insight-panel-heading"><h3>{title}</h3><p>{description}</p></div>{children}</section>;
}

function Rate({ passed, total, large = false }) {
  return <div className={`insight-rate${large ? ' is-overall' : ''}`}>
    <strong>{percent(total > 0 ? passed / total : null)}</strong>
    <span>{number(passed)} / {number(total)}</span>
    <div className="insight-rate-track" aria-hidden="true"><i style={{ width: `${total > 0 ? passed / total * 100 : 0}%` }} /></div>
  </div>;
}

export default function AnalyticsModal({ isOpen, onClose, visibleModels, allData, filteredData, csvData, modelsMeta, onSelectSample }) {
  const [scope, setScope] = useState('filtered');
  const [selectedGroup, setSelectedGroup] = useState('mixed');
  const [showAllServices, setShowAllServices] = useState(false);
  const dialogRef = useRef(null);
  const closeRef = useRef(null);
  const samples = scope === 'all' ? allData : (filteredData || allData);
  const data = useMemo(() => isOpen ? summarize(samples, csvData, visibleModels, modelsMeta) : null, [isOpen, samples, csvData, visibleModels, modelsMeta]);
  const endings = useMemo(() => {
    if (!isOpen) return [];
    const counts = new Map();
    for (const sample of samples) for (const model of visibleModels) {
      const info = sample.models[model];
      if (!info) continue;
      const reason = getTerminationReason(info, csvData[sample.sample_id]?.[model]) || 'unreported';
      counts.set(reason, (counts.get(reason) || 0) + 1);
    }
    return [...counts].sort((a, b) => b[1] - a[1]);
  }, [isOpen, samples, csvData, visibleModels]);

  useEffect(() => {
    if (!isOpen) return;
    const previousFocus = document.activeElement;
    const oldOverflow = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    closeRef.current?.focus();
    function onKey(event) {
      if (event.key === 'Escape') onClose();
      if (event.key !== 'Tab') return;
      const nodes = [...dialogRef.current.querySelectorAll('button:not([disabled]), select, a[href], [tabindex="0"]')].filter(node => node.getClientRects().length);
      const first = nodes[0], last = nodes[nodes.length - 1];
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
    }
    document.addEventListener('keydown', onKey);
    return () => {
      document.body.style.overflow = oldOverflow;
      document.removeEventListener('keydown', onKey);
      previousFocus?.isConnected && previousFocus.focus();
    };
  }, [isOpen]);

  if (!isOpen || !data) return null;
  const { overview, consistency } = data;
  const visibleServices = showAllServices ? data.services : data.services.slice(0, 8);
  const maxServiceCount = Math.max(1, ...data.services.map(service => service.evaluated));
  const inspectionSamples = consistency[selectedGroup] || [];
  const sameModel = new Set(data.columns.map(column => modelsMeta?.[column.key]?.model_name || column.label)).size === 1;
  const columnName = column => {
    const suffix = column.evalName?.match(/run[ -]?(\d+)$/i);
    return sameModel && suffix ? `Run ${suffix[1]}` : column.label;
  };
  const endingTotal = endings.reduce((sum, [, count]) => sum + count, 0);

  return <div className="insights-overlay" onClick={event => event.target === event.currentTarget && onClose()}>
    <div className="insights-dialog" role="dialog" aria-modal="true" aria-labelledby="insights-title" ref={dialogRef}>
      <div className="insights-header">
        <h2 id="insights-title">Analytics</h2>
        <button className="insights-close outline secondary" onClick={onClose} ref={closeRef}>Back to results <span aria-hidden="true">×</span></button>
      </div>
      <div className="insights-scope">
        <label>Scope <select value={scope} onChange={event => setScope(event.target.value)} aria-label="Analytics sample scope"><option value="filtered">Current filtered samples</option><option value="all">All loaded samples</option></select></label>
        <span><strong>{number(samples.length)}</strong> of {number(allData.length)} tasks · <strong>{number(data.columns.length)}</strong> visible result {data.columns.length === 1 ? 'column' : 'columns'}</span>
      </div>
      {!samples.length || !data.columns.length ? <div className="sample-empty-state"><h2>No results in this selection</h2><p>Choose all loaded samples or show a model in the viewer.</p></div> : <div className="insights-body">
        <div className="insight-facts">
          <div className="insight-fact"><span>Task success</span><strong>{percent(overview.rate)}</strong><small>{number(overview.pass)} of {number(overview.evaluated)} scored attempts</small></div>
          <div className="insight-fact"><span>Passed in every column</span><strong>{data.columns.length > 1 ? number(consistency.allPass.length) : '—'}</strong><small>{data.columns.length > 1 ? `of ${number(consistency.eligible)} comparable tasks` : 'Compare two or more columns'}</small></div>
          <div className="insight-fact"><span>Mixed outcomes</span><strong>{data.columns.length > 1 ? number(consistency.mixed.length) : '—'}</strong><small>{data.columns.length > 1 ? 'Tasks with both a pass and a fail' : 'Compare two or more columns'}</small></div>
          <div className="insight-fact"><span>Scoring coverage</span><strong>{number(overview.evaluated)}<em> / {number(overview.total)}</em></strong><small>{number(overview.errors)} errors or skips · {number(overview.unscored)} unscored · {number(overview.missing)} without a result</small></div>
        </div>

        <Panel title="Success by task setting" description="Success is the share of fully scored attempts that passed." className="insight-full">
          <div className="insight-table-scroll"><table className="insight-table setting-table"><thead><tr><th scope="col">Result column</th>{data.settings.map(setting => <th scope="col" key={setting.key} title={setting.label}>{setting.key}<small>{number(setting.tasks)} tasks</small></th>)}<th scope="col">Overall</th></tr></thead><tbody>
            {data.columns.map(column => <tr key={column.key}><th scope="row" title={column.evalName}><strong>{columnName(column)}</strong><small>{sameModel ? modelsMeta?.[column.key]?.model_name || column.label : column.evalName}</small></th>{data.settings.map(setting => { const value = setting.columns.find(item => item.key === column.key); return <td key={setting.key}><Rate passed={value?.pass || 0} total={value?.evaluated || 0} /></td>; })}<td><Rate passed={column.pass} total={column.evaluated} large /></td></tr>)}
          </tbody></table></div>
          <div className="setting-definitions"><span><b>ST</b> Single-turn</span><span><b>IF</b> Single-turn + instructions</span><span><b>MT</b> Multi-turn</span><span><b>MTIF</b> Multi-turn + instructions</span></div>
        </Panel>

        <div className="insight-grid">
          <Panel title={sameModel ? 'Consistency across runs' : 'Agreement across columns'} description="Only tasks with a pass/fail outcome in every visible column are included.">
            {data.columns.length < 2 ? <p className="insight-empty">Show at least two result columns to compare outcomes.</p> : <>
              <div className="agreement-bar" aria-label="Task outcome distribution">{GROUPS.map(group => consistency[group.key].length > 0 && <button key={group.key} className={`agreement-segment ${group.tone}`} style={{ flexGrow: consistency[group.key].length }} onClick={() => setSelectedGroup(group.key)} aria-label={`${group.label}: ${consistency[group.key].length} tasks`}>{consistency[group.key].length}</button>)}</div>
              <div className="agreement-groups">{GROUPS.map(group => <button className={`agreement-choice ${group.tone}${selectedGroup === group.key ? ' active' : ''}`} onClick={() => setSelectedGroup(group.key)} key={group.key} aria-pressed={selectedGroup === group.key}><i />{group.label}<b>{number(consistency[group.key].length)}</b></button>)}</div>
              <p className="insight-note">{number(consistency.eligible)} comparable tasks · {number(consistency.excluded)} excluded</p>
              <div className="insight-sample-list">{inspectionSamples.slice(0, 5).map(sample => <button key={sample.sample_id} onClick={() => onSelectSample?.(sample.sample_id)} title={sample.query}><span>{sample.query || sample.sample_id}</span><small>Inspect</small></button>)}{!inspectionSamples.length && <p className="insight-empty">No tasks in this group.</p>}</div>
              {inspectionSamples.length > 5 && <p className="insight-note">Showing 5 of {number(inspectionSamples.length)} tasks in sample order.</p>}
            </>}
          </Panel>

          <Panel title="Which checks fail?" description="Each rate uses the recorded pass and fail verdicts for that check. A scoring error can leave several checks unresolved.">
            <div className="check-breakdown">{data.checks.map(check => <div className="check-breakdown-row" key={check.key}><div><span>{check.label}</span><strong>{percent(check.applicable > 0 ? check.fail / check.applicable : null)}</strong></div><div className="check-track"><i style={{ width: `${check.applicable > 0 ? check.fail / check.applicable * 100 : 0}%` }} /></div><small>{check.applicable ? `${number(check.fail)} failed / ${number(check.applicable)} scored` : 'No scored checks'}{check.errors > 0 && ` · ${number(check.errors)} verifier ${check.errors === 1 ? 'error' : 'errors'}`}{check.unresolved > 0 && ` · ${number(check.unresolved)} unresolved`}</small></div>)}</div>
          </Panel>

          <Panel title="Execution effort" description="Medians exclude missing values; n is the number of included attempts.">
            <div className="insight-table-scroll"><table className="insight-table effort-table"><thead><tr><th>Column</th><th>Tool calls</th><th>Model calls</th><th>Time<small>minutes</small></th><th>User turns</th></tr></thead><tbody>{data.columns.map(column => <tr key={column.key}><th title={column.evalName}>{columnName(column)}</th>{['toolCalls','modelCalls','minutes','turns'].map(key => <td key={key}>{metric(column.execution[key].median)}<small>n = {number(column.execution[key].observed)}</small></td>)}</tr>)}</tbody></table></div>
          </Panel>

          <Panel title="How attempts ended" description="A completed attempt can still fail verification.">
            <div className="ending-list">{endings.map(([reason, count]) => <div key={reason}><span>{TERMINATION_BADGE[reason]?.label || ({completed:'Completed',unreported:'Not recorded'}[reason]) || reason.replaceAll('_', ' ')}</span><div className="ending-track"><i style={{ width: `${endingTotal ? count / endingTotal * 100 : 0}%` }} /></div><strong>{number(count)}</strong></div>)}</div>
          </Panel>
        </div>

        <Panel title="Service coverage" description="Success refers to the whole task. An attempt can appear under multiple services.">
          <div className="insight-table-scroll"><table className="insight-table service-table"><thead><tr><th>Service</th><th>Scored attempts using it</th><th>Task success</th></tr></thead><tbody>{visibleServices.map(service => <tr key={service.name}><th>{service.name}</th><td><div className="service-usage"><div><i style={{ width: `${service.evaluated / maxServiceCount * 100}%` }} /></div><span>{number(service.evaluated)}</span></div></td><td><strong>{percent(service.rate)}</strong><small>{number(service.pass)} / {number(service.evaluated)} passed</small></td></tr>)}</tbody></table></div>
          {!visibleServices.length && <p className="insight-empty">No service calls recorded for these attempts.</p>}
          {data.services.length > 8 && <button className="insight-more outline secondary" onClick={() => setShowAllServices(value => !value)}>{showAllServices ? 'Show top 8 services' : `Show all ${data.services.length} services`}</button>}
        </Panel>
        <p className="insights-footnote">Each task can contribute one attempt per visible result column.</p>
      </div>}
    </div>
  </div>;
}
