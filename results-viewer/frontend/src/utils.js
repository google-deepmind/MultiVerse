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

import { VERIFIERS } from './constants.js';

// Distinct, theme-friendly hues for tagging which eval a column came from.
// Cycled by the eval's position in the loaded set so the same eval keeps a
// stable color across the stats cards, column headers, and filter chips.
const EVAL_PALETTE = [
  '#b9ddff', '#d6bcff', '#ffd1ab', '#a9e8d0',
  '#ffc1da', '#d5eba8', '#ffe5a6', '#bbc7ff',
];

export function getEvalColor(evalName, evalNames) {
  const idx = (evalNames || []).indexOf(evalName);
  if (idx < 0) return '#888';
  return EVAL_PALETTE[idx % EVAL_PALETTE.length];
}

// Order column/model keys to match the order the evals were given on the
// command line. `evalNames` is the server's authoritative command-order list
// (a plain list comprehension over the input dirs), so we rank each column by
// its eval's position there. Within a single eval (multiple action models) we
// fall back to `modelsMeta` key order. First appearance in the
// (sample_id-sorted) sample list is not used: it diverges from the command
// whenever the first samples don't cover every eval. `modelsMeta` key order
// alone does not reliably follow the command order either.
export function orderModelKeys(keys, modelsMeta, evalNames) {
  const evalRank = new Map((evalNames || []).map((n, i) => [n, i]));
  const metaKeys = Object.keys(modelsMeta || {});
  const keyRank = new Map(metaKeys.map((k, i) => [k, i]));
  const rankEval = k => {
    const ev = ((modelsMeta || {})[k] || {}).eval_name;
    return evalRank.has(ev) ? evalRank.get(ev) : Infinity;
  };
  const rankKey = k => (keyRank.has(k) ? keyRank.get(k) : Infinity);
  return Array.from(keys).sort((a, b) => {
    const ea = rankEval(a), eb = rankEval(b);
    if (ea !== eb) return ea - eb;
    return rankKey(a) - rankKey(b);
  });
}

export function escapeHtml(text) {
  if (!text) return '';
  return text.replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#039;');
}

// Copy text to the clipboard; resolves to whether it worked. A browser offers
// the Clipboard API only on https:// and on localhost, so a viewer opened as
// http:// on another machine copies through a temporary text area.
export async function copyText(text) {
  if (window.isSecureContext && navigator.clipboard) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch { /* Try the text area below. */ }
  }
  const area = document.createElement('textarea');
  area.value = text;
  area.setAttribute('readonly', '');
  area.style.position = 'fixed';
  area.style.top = '0';
  area.style.opacity = '0';
  document.body.appendChild(area);
  area.select();
  let copied = false;
  try { copied = document.execCommand('copy'); } catch { copied = false; }
  document.body.removeChild(area);
  return copied;
}

export function extractTextContent(content) {
  if (typeof content === 'string') {
    return content;
  }
  if (Array.isArray(content)) {
    return content.map(c => typeof c === 'string' ? c : c.text || '').join('');
  }
  return '';
}

// Majority-voting verifier support. Scoring rates each sample NUMBER_OF_VERIFIER_VOTES
// times; result JSONs carry `verifier_votes` = [{voter_id, <dim>: {output_text,
// verdict}, ...}, ...] and the scalar outcome fields hold the majority
// verdict. For a result without a votes list, getVoteTally returns null and
// hasSplitVotes returns false.
const ratedVerifiers = VERIFIERS.filter(verifier => verifier.voteDim);
export const VOTE_DIMS = ratedVerifiers.map(verifier => verifier.voteDim);

// Tally for one dimension: { agree, total, split } where `agree` counts the
// votes matching the majority verdict (e.g. 2/3 = a split worth inspecting).
export function getVoteTally(metrics, dimKey) {
  if (!VOTE_DIMS.includes(dimKey)) return null;
  const votes = metrics && metrics.verifier_votes;
  if (!Array.isArray(votes) || votes.length === 0) return null;
  const outcomes = votes
    .map(v => v && v[dimKey] && v[dimKey].verdict)
    .filter(o => o === true || o === false);
  if (outcomes.length === 0) return null;
  const majority = outcomes.filter(Boolean).length * 2 > outcomes.length;
  const agree = outcomes.filter(o => o === majority).length;
  return { agree, total: outcomes.length, split: agree < outcomes.length };
}

export function hasSplitVotes(metrics) {
  return VOTE_DIMS.some(d => {
    const tally = getVoteTally(metrics, d);
    return tally && tally.split;
  });
}

// A task belongs to the runs the server lists in `sample.runs`. A column owes
// a result only for the tasks of its run, so runs on different task sets
// shown side by side are not missing each other's tasks. Without the list
// (an older server) every column is taken to include the task.
export function runCoversTask(sample, evalName) {
  return !Array.isArray(sample.runs) || !evalName || sample.runs.includes(evalName);
}

// The visible columns that have, or owe, a result for this task.
export function columnsOfTask(sample, visibleModels, modelsMeta) {
  return Array.from(visibleModels).filter(
    m => sample.models[m] || runCoversTask(sample, modelsMeta?.[m]?.eval_name)
  );
}

function diagnostic(value) {
  if (typeof value !== 'string') return null;
  const message = value.trim();
  return message && message !== 'None' ? message : null;
}

export function hasSetupError(metrics) {
  return diagnostic(metrics.setup_errors) !== null;
}

export function getVerifierDiagnostic(metrics, verifier) {
  return diagnostic(metrics[verifier.errorMetric]);
}

function verifierStatus(metrics, verifier) {
  const value = metrics[`verifier_${verifier.voteDim}_status`];
  return value == null ? null : String(value).toLowerCase();
}

// A failed vote leaves every applicable check without a verdict. Only a
// diagnostic for this specific check identifies its verifier as the cause.
export function getVerifierIssue(metrics, verifier) {
  if (!verifier.voteDim) return null;
  const status = verifierStatus(metrics, verifier);
  if (status !== null && status !== 'error') return null;
  if (getVerifierDiagnostic(metrics, verifier)) return 'error';
  return status === 'error' ? 'unresolved' : null;
}

export function getSampleModelStatus(sample, model, csvData) {
  const info = sample.models?.[model];
  if (!info) return null;
  if (info.not_run) return 'not_run';

  const metrics = csvData[sample.sample_id]?.[model] || {};
  if (info.skipped || metrics.skipped === true) return 'skipped';

  // Match scored_model_cases in multiverse/results/summary.py. Modern results
  // record which raters applied. Legacy results only guarantee the core checks.
  const assertion = metrics.final_assertion_verdict;
  const db = metrics.verifier_dblevel_verdict;
  const hasStatuses = ratedVerifiers.some(v => verifierStatus(metrics, v) !== null);
  const ratersComplete = hasStatuses ? ratedVerifiers.every(v => {
    const status = verifierStatus(metrics, v);
    return status === 'not_applicable' || (status === 'scored' && typeof metrics[v.metric] === 'boolean');
  }) : typeof db === 'boolean';

  if (typeof assertion !== 'boolean' || !ratersComplete) {
    const scoringError = hasSetupError(metrics) || ratedVerifiers.some(v => getVerifierIssue(metrics, v));
    return scoringError ? 'error' : 'unscored';
  }
  return db === true && assertion && !ratedVerifiers.some(v => metrics[v.metric] === false) ? 'pass' : 'fail';
}

// The list groups skips with errors and distinguishes unfinished runs from
// tasks that have no entry in the column.
export function getCellOutcome(sample, model, csvData) {
  const status = getSampleModelStatus(sample, model, csvData);
  if (status === null) return 'missing';
  if (status === 'not_run') return 'not_finished';
  return status === 'skipped' ? 'error' : status;
}

// The outcomes of the listed tasks over the visible columns whose runs
// include them, as counts by outcome.
export function countOutcomes(samples, visibleModels, modelsMeta, csvData) {
  const counts = { pass: 0, fail: 0, error: 0, unscored: 0, not_finished: 0, missing: 0 };
  samples.forEach(sample => {
    columnsOfTask(sample, visibleModels, modelsMeta).forEach(model => {
      counts[getCellOutcome(sample, model, csvData)]++;
    });
  });
  return counts;
}

export function computeDiff(obj1, obj2) {
  if (obj1 === obj2) return { type: 'same', value: obj1 };

  if (typeof obj1 !== typeof obj2 || obj1 === null || obj2 === null) {
    return { type: 'changed', old: obj1, new: obj2 };
  }

  if (Array.isArray(obj1) && Array.isArray(obj2)) {
    if (obj1.length !== obj2.length)
      return { type: 'changed', old: obj1, new: obj2 };
    const diffs = {};
    let hasChanges = false;
    obj1.forEach((val, i) => {
      const res = computeDiff(val, obj2[i]);
      if (res.type !== 'same') hasChanges = true;
      diffs[i] = res;
    });
    return hasChanges ? { type: 'object', value: diffs, isArray: true } :
      { type: 'same', value: obj1 };
  }

  if (typeof obj1 === 'object') {
    const keys = new Set([...Object.keys(obj1), ...Object.keys(obj2)]);
    const diffs = {};
    let hasChanges = false;

    keys.forEach(key => {
      if (!(key in obj1)) {
        diffs[key] = { type: 'added', value: obj2[key] };
        hasChanges = true;
      } else if (!(key in obj2)) {
        diffs[key] = { type: 'removed', value: obj1[key] };
        hasChanges = true;
      } else {
        const res = computeDiff(obj1[key], obj2[key]);
        if (res.type !== 'same') hasChanges = true;
        diffs[key] = res;
      }
    });
    return hasChanges ? { type: 'object', value: diffs } :
      { type: 'same', value: obj1 };
  }

  return { type: 'changed', old: obj1, new: obj2 };
}

export function renderDiffTree(diff, indent = 0) {
  const pad = '  '.repeat(indent);

  if (diff.type === 'same') {
    return `<span style="color: grey;">${escapeHtml(JSON.stringify(diff.value, null, 2).replace(/\n/g, '\n' + pad))}</span>`;
  }

  if (diff.type === 'added') {
    return `<span class="diff-added" style="background:#e6fffa; display:inline-block; width:100%">${escapeHtml(JSON.stringify(diff.value, null, 2).replace(/\n/g, '\n' + pad))}</span>`;
  }

  if (diff.type === 'removed') {
    return `<span class="diff-removed" style="background:#ffebee; text-decoration:line-through; color:#b71c1c; display:inline-block; width:100%">${escapeHtml(JSON.stringify(diff.value, null, 2).replace(/\n/g, '\n' + pad))}</span>`;
  }

  if (diff.type === 'changed') {
    return `<span class="diff-changed" style="background:#fff8e1; color:#f57f17;">${escapeHtml(JSON.stringify(diff.old))} &rarr; ${escapeHtml(JSON.stringify(diff.new))}</span>`;
  }

  if (diff.type === 'object') {
    const openChar = diff.isArray ? '[' : '{';
    const closeChar = diff.isArray ? ']' : '}';
    let html = `${openChar}\n`;

    Object.keys(diff.value).forEach(key => {
      const val = diff.value[key];
      const keyStr = diff.isArray ? '' : `"${key}": `;
      let lineContent = renderDiffTree(val, indent + 1);
      let wrapperClass = '';
      if (val.type === 'added') wrapperClass = 'diff-added';
      if (val.type === 'removed') wrapperClass = 'diff-removed';

      html += `${pad}  <span class="${wrapperClass}">${keyStr}${lineContent}</span>,\n`;
    });

    html += `${pad}${closeChar}`;
    return html;
  }
  return '';
}
