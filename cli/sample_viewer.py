#!/usr/bin/env python3
# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""
Web UI for browsing and filtering the tasks of a dataset.

The list page holds one short entry per task. A task's content is fetched when
the task is opened and shown in sections: the task itself, the reference
answer, the verification, the environment, and the raw JSON.

Usage (standalone):
    python cli/sample_viewer.py --input hf://datasets/google/MultiVerse@v1.1.0/data/ST

Usage (via multiverse CLI):
    multiverse samples --input hf://datasets/google/MultiVerse@v1.1.0/data/ST
    multiverse samples --input /path/to/data/ST --port 7082
"""

import argparse
import json
import os
import sys
from urllib.parse import urlencode

from flask import abort
from flask import Flask
from flask import render_template_string
from flask import request
from flask import send_file

# PROJECT_ROOT is parent of cli/ directory
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
  sys.path.insert(0, PROJECT_ROOT)

app = Flask(__name__)
TASKS = []
DATASET = ""

PER_PAGE = 20
QUERY_PREVIEW_CHARS = 260
# The favicon of the task browser: the MultiVerse mark on a blue tile. Each web
# page of the repository has a tile of its own color and a tab title that
# starts with its own name, so that browser tabs can be told apart (the colors
# are listed in visualizer/branding/README.md).
STATIC_DIR = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "sample_viewer_static"
)
FAVICONS = {"favicon.svg": "image/svg+xml", "favicon-32.png": "image/png"}

# The list entries of TASKS. The list object is kept so that a replaced TASKS
# is noticed.
_SUMMARY_CACHE = {"tasks": None, "count": -1, "summaries": []}


PAGE_STYLE = r"""
:root, :root[data-theme="dark"] {
  color-scheme: dark;
  --bg: #202126; --surface: #292b32; --raised: #34363f; --border: #454852;
  --text: #f1f2f5; --muted: #b8bcc8; --accent: #c4b8e8; --focus: #c4b8e833;
  --button-fill: #ded4f3; --button-ink: #3f3458; --button-hover: #e8dff7;
  --input: #24262d; --selection: #5e5476; --scrollbar: #676c7b;
  --success: #a3ebcf; --warning: #ffcea9; --info: #9ddcff; --danger: #ffb4cc;
  --mark: #6b5a1e; --shadow: 0 12px 35px #00000050;
}
:root[data-theme="light"] {
  color-scheme: light;
  --bg: #f7f8fa; --surface: #ffffff; --raised: #f0f1f4; --border: #dadde4;
  --text: #30323b; --muted: #686d7b; --accent: #766092; --focus: #a78bc330;
  --button-fill: #ded4f3; --button-ink: #3f3458; --button-hover: #d2c5ec;
  --input: #ffffff; --selection: #e4dced; --scrollbar: #b9bec9;
  --success: #226a4e; --warning: #95501c; --info: #2f6690; --danger: #a42b55;
  --mark: #ffe58a; --shadow: 0 12px 35px #21153f25;
}
* { box-sizing: border-box; scrollbar-width: thin; scrollbar-color: var(--scrollbar) transparent; }
html { font-size: 16px; }
body {
  margin: 0; background: var(--bg); color: var(--text); line-height: 1.5;
  font-family: 'Google Sans', ui-sans-serif, system-ui, -apple-system, 'Segoe UI', sans-serif;
}
::selection { background: var(--selection); }
button, input, select { font: inherit; color: inherit; }
button { cursor: pointer; }
:where(button, a, input, select, summary):focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
a { color: var(--accent); }
code, pre, .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }

.top {
  display: flex; align-items: center; gap: 28px; min-height: 84px; padding: 16px 28px;
  background: var(--surface); border-bottom: 1px solid var(--border);
}
.brand { display: flex; align-items: center; gap: 12px; flex-shrink: 0; }
.brand-mark { border-radius: 9px; }
.brand-name { color: var(--accent); font-size: 12px; letter-spacing: .09em; font-weight: 700; text-transform: uppercase; }
.brand h1 { font-size: 21px; line-height: 1.3; font-weight: 500; letter-spacing: -.025em; margin: 2px 0 0; }
.context { display: flex; flex-direction: column; gap: 3px; min-width: 0; padding-left: 26px; border-left: 1px solid var(--border); flex: 1; }
.context-label { color: var(--muted); font-size: 12px; }
.context-value { font-family: ui-monospace, SFMono-Regular, Consolas, monospace; font-size: 13px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ghost {
  display: inline-flex; align-items: center; gap: 6px; padding: 8px 14px; border-radius: 8px;
  border: 1px solid var(--border); background: transparent; color: var(--muted); font-size: 14px; text-decoration: none;
}
.ghost:hover { border-color: var(--accent); color: var(--accent); background: var(--raised); }
.primary { padding: 8px 18px; border-radius: 8px; border: 1px solid transparent; background: var(--button-fill); color: var(--button-ink); font-weight: 600; font-size: 14px; }
.primary:hover { background: var(--button-hover); }

main { max-width: 1320px; margin: 0 auto; padding: 24px 28px 64px; }

.filters { background: var(--surface); border: 1px solid var(--border); border-radius: 12px; padding: 16px 18px; }
.filter-row { display: flex; flex-wrap: wrap; align-items: flex-end; gap: 14px; }
.field { display: flex; flex-direction: column; gap: 5px; font-size: 12px; color: var(--muted); }
.field.grow { flex: 1 1 280px; }
.field input, .field select {
  height: 38px; padding: 0 12px; border-radius: 8px; border: 1px solid var(--border);
  background: var(--input); color: var(--text); font-size: 14px;
}
.field input::placeholder { color: var(--muted); opacity: .8; }
.field input:focus, .field select:focus { border-color: var(--accent); box-shadow: 0 0 0 3px var(--focus); outline: none; }
.buttons { flex-direction: row; gap: 8px; }
.connectors { margin-top: 14px; padding-top: 12px; border-top: 1px solid var(--border); }
.connectors > summary { cursor: pointer; font-size: 14px; color: var(--text); list-style: none; display: flex; align-items: center; gap: 10px; }
.connectors > summary::-webkit-details-marker { display: none; }
.connectors > summary::before { content: '▸'; color: var(--muted); width: 10px; }
.connectors[open] > summary::before { content: '▾'; }
.pill { font-size: 12px; padding: 2px 9px; border-radius: 999px; background: var(--raised); color: var(--muted); border: 1px solid var(--border); }
.pill.on { color: var(--accent); border-color: var(--accent); }
.hint { color: var(--muted); font-size: 12px; margin-left: auto; }
.chips { display: flex; flex-wrap: wrap; gap: 7px; margin-top: 12px; }
.chip { display: inline-flex; align-items: center; gap: 7px; padding: 4px 10px; border-radius: 999px; border: 1px solid var(--border); font-size: 13px; color: var(--muted); cursor: pointer; user-select: none; }
.chip input { position: absolute; opacity: 0; pointer-events: none; }
.chip:hover { border-color: var(--accent); color: var(--text); }
.chip:has(input:checked) { background: var(--raised); border-color: var(--accent); color: var(--accent); }
.chip:has(input:focus-visible) { outline: 2px solid var(--accent); outline-offset: 2px; }
.chip-count { font-size: 11px; opacity: .7; }

.result-line { margin: 20px 2px 12px; color: var(--muted); font-size: 14px; }
.result-line b { color: var(--text); font-weight: 600; }

.task { background: var(--surface); border: 1px solid var(--border); border-radius: 12px; margin-bottom: 10px; overflow: hidden; }
.task.open { border-color: var(--accent); box-shadow: var(--shadow); }
.task-head { display: grid; grid-template-columns: 18px minmax(0, 1fr); gap: 4px 10px; width: 100%; padding: 14px 18px; background: transparent; border: 0; text-align: left; }
.task-head:hover { background: var(--raised); }
.chev { color: var(--muted); font-size: 12px; line-height: 24px; transition: transform .15s; }
.task.open .chev { transform: rotate(90deg); }
.task-line { display: flex; align-items: baseline; gap: 12px; min-width: 0; }
.task-title { font-size: 16px; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.task-id { font-family: ui-monospace, SFMono-Regular, Consolas, monospace; font-size: 12px; color: var(--muted); flex-shrink: 0; }
.task-query { grid-column: 2; color: var(--muted); font-size: 14px; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
.task.open .task-query { display: none; }
.task-tags { grid-column: 2; display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-top: 4px; }
.tag { font-size: 12px; padding: 2px 9px; border-radius: 6px; border: 1px solid var(--border); background: var(--raised); color: var(--muted); white-space: nowrap; }
.tag.turn { color: var(--info); }
.tag.instr { color: var(--accent); }
.tag.conn { font-family: ui-monospace, SFMono-Regular, Consolas, monospace; font-size: 11.5px; background: transparent; }
.tag-meta { font-size: 12px; color: var(--muted); margin-left: 4px; }
.empty { padding: 48px 20px; text-align: center; color: var(--muted); background: var(--surface); border: 1px dashed var(--border); border-radius: 12px; }

.task-body { border-top: 1px solid var(--border); }
.loading, .failed { padding: 22px; color: var(--muted); font-size: 14px; }
.failed { color: var(--danger); }
.tabs { display: flex; gap: 2px; padding: 0 12px; border-bottom: 1px solid var(--border); background: var(--surface); overflow-x: auto; }
.tab { padding: 11px 14px; border: 0; border-bottom: 2px solid transparent; background: transparent; color: var(--muted); font-size: 14px; white-space: nowrap; }
.tab:hover { color: var(--text); }
.tab[aria-selected="true"] { color: var(--accent); border-bottom-color: var(--accent); font-weight: 600; }
.tab .n { font-size: 12px; opacity: .75; margin-left: 5px; font-weight: 400; }
.panel { padding: 20px 22px 24px; background: var(--bg); }
.section { margin-bottom: 22px; }
.section:last-child { margin-bottom: 0; }
.section > h3 { margin: 0 0 8px; font-size: 12px; font-weight: 700; letter-spacing: .07em; text-transform: uppercase; color: var(--muted); }
.section > h3 .n { font-weight: 400; letter-spacing: 0; text-transform: none; margin-left: 6px; }
.note { color: var(--muted); font-size: 13px; margin: -2px 0 8px; }
.prose { margin: 0; padding: 12px 16px; background: var(--surface); border: 1px solid var(--border); border-radius: 10px; white-space: pre-wrap; overflow-wrap: anywhere; font-size: 14.5px; line-height: 1.55; font-family: inherit; }
.prose.query { border-left: 3px solid var(--accent); font-size: 15px; }
.code { margin: 0; padding: 12px 14px; background: var(--input); border: 1px solid var(--border); border-radius: 8px; font-size: 12.5px; line-height: 1.5; white-space: pre-wrap; overflow-wrap: anywhere; max-height: 520px; overflow: auto; }
.code .k { color: var(--accent); } .code .s { color: var(--success); } .code .n { color: var(--warning); } .code .l { color: var(--info); }
.more { margin-top: 6px; padding: 3px 10px; border-radius: 6px; border: 1px solid var(--border); background: transparent; color: var(--accent); font-size: 12.5px; }
.more:hover { background: var(--raised); }
mark { background: var(--mark); color: inherit; border-radius: 3px; padding: 0 1px; }

.items { display: flex; flex-direction: column; gap: 8px; }
.item { padding: 11px 14px; background: var(--surface); border: 1px solid var(--border); border-radius: 10px; font-size: 14.5px; }
.item-head { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-bottom: 5px; font-size: 12px; color: var(--muted); }
.item-text { white-space: pre-wrap; overflow-wrap: anywhere; }
.item.off { opacity: .6; }
.sub { margin-top: 8px; }
.sub > summary, .fold > summary { cursor: pointer; font-size: 13px; color: var(--accent); }
.sub ul { margin: 8px 0 0; padding-left: 20px; color: var(--text); font-size: 13.5px; }
.sub li { margin-bottom: 5px; }
.fold { background: var(--surface); border: 1px solid var(--border); border-radius: 10px; padding: 10px 14px; margin-bottom: 8px; }
.fold[open] > summary { margin-bottom: 10px; }
.fold > summary .n { color: var(--muted); margin-left: 8px; font-size: 12px; }
.kv { display: grid; grid-template-columns: 190px minmax(0, 1fr); gap: 8px 16px; font-size: 14px; margin: 0; }
.kv dt { color: var(--muted); }
.kv dd { margin: 0; white-space: pre-wrap; overflow-wrap: anywhere; }
.rubrics { width: 100%; border-collapse: collapse; background: var(--surface); border: 1px solid var(--border); border-radius: 10px; overflow: hidden; font-size: 14px; }
.rubrics td { padding: 9px 14px; border-top: 1px solid var(--border); vertical-align: top; }
.rubrics tr:first-child td { border-top: 0; }
.rubrics td.num { width: 44px; color: var(--muted); text-align: right; font-size: 12px; padding-right: 4px; }
.rubrics td.kind { width: 150px; }
.rubrics tr.off { opacity: .6; }

.steps { display: flex; flex-direction: column; gap: 8px; }
.step { display: grid; grid-template-columns: 104px minmax(0, 1fr); gap: 12px; align-items: start; }
.step-label { font-size: 12px; color: var(--muted); text-align: right; padding-top: 10px; }
.step-label b { display: block; color: var(--text); font-weight: 600; }
.step.user .step-label b { color: var(--info); }
.step.call .step-label b, .step.code .step-label b { color: var(--accent); }
.step.result .step-label b { color: var(--success); }
.bubble { padding: 10px 14px; background: var(--surface); border: 1px solid var(--border); border-radius: 10px; font-size: 14.5px; white-space: pre-wrap; overflow-wrap: anywhere; }
.step.user .bubble { background: var(--raised); }
.step.thought .bubble, .step.system .bubble { color: var(--muted); font-size: 13.5px; }
.call-name { font-family: ui-monospace, SFMono-Regular, Consolas, monospace; font-size: 13.5px; font-weight: 600; margin-bottom: 8px; white-space: normal; }
.call-name .ns { color: var(--muted); font-weight: 400; }
.bubble > summary { cursor: pointer; white-space: normal; }
.bubble[open] > summary { margin-bottom: 8px; }
.bubble .code { max-height: 360px; }
.toolbar { display: flex; align-items: center; gap: 10px; margin-bottom: 12px; font-size: 13px; color: var(--muted); }

.tree { font-family: ui-monospace, SFMono-Regular, Consolas, monospace; font-size: 12.5px; line-height: 1.6; }
.tree summary { cursor: pointer; }
.tree .k { color: var(--accent); }
.tree .meta { color: var(--muted); margin-left: 6px; }
.tree-children { margin-left: 18px; padding-left: 10px; border-left: 1px solid var(--border); }
.leaf { white-space: pre-wrap; overflow-wrap: anywhere; padding-left: 14px; }
.leaf .s { color: var(--success); } .leaf .n { color: var(--warning); } .leaf .l { color: var(--info); }

.pagination { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-top: 22px; font-size: 14px; }
.pagination a, .pagination span { min-width: 36px; padding: 7px 11px; border-radius: 8px; text-align: center; text-decoration: none; color: var(--muted); border: 1px solid transparent; }
.pagination a:hover { border-color: var(--accent); color: var(--accent); }
.pagination .current { background: var(--raised); border-color: var(--accent); color: var(--accent); font-weight: 600; }

@media (max-width: 760px) {
  .top { flex-wrap: wrap; gap: 12px 16px; padding: 14px 16px; }
  .context { order: 3; flex-basis: 100%; padding: 8px 0 0; border-left: 0; border-top: 1px solid var(--border); }
  main { padding: 16px 16px 48px; }
  .hint { display: none; }
  .task-line { flex-direction: column; gap: 0; }
  .task-title { white-space: normal; }
  .step { grid-template-columns: 1fr; gap: 2px; }
  .step-label { text-align: left; padding-top: 0; }
  .step-label b { display: inline; margin-right: 6px; }
  .kv { grid-template-columns: 1fr; gap: 2px 0; }
  .kv dd { margin-bottom: 8px; }
}
"""


PAGE_SCRIPT = r"""
const NEEDLE = (document.body.dataset.search || '').toLowerCase();
const LONG_TEXT = 1400;

function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === false || v === null || v === undefined) continue;
    if (k === 'class') el.className = v; else el.setAttribute(k, v === true ? '' : v);
  }
  for (const c of children.flat()) if (c !== null && c !== undefined && c !== false) el.append(c);
  return el;
}
const has = (text) => NEEDLE && String(text).toLowerCase().includes(NEEDLE);
const isObj = (v) => v !== null && typeof v === 'object' && !Array.isArray(v);
const list = (v) => Array.isArray(v) ? v : [];
const str = (v) => typeof v === 'string' ? v : '';
const pretty = (v) => typeof v === 'string' ? v : JSON.stringify(v, null, 2);
const size = (n) => n > 1048576 ? (n / 1048576).toFixed(1) + ' MB' : n > 1024 ? Math.round(n / 1024) + ' KB' : n + ' B';

// Text that is long is cut, with a button to show the rest. Text that holds
// the search term is shown whole so that the match is visible.
function longText(text, cls) {
  const el = h('div', {class: cls});
  if (text.length <= LONG_TEXT || has(text)) { el.textContent = text; return el; }
  const shown = h('span', {}, text.slice(0, LONG_TEXT) + ' …');
  const button = h('button', {class: 'more', type: 'button'}, `Show all (${(text.length - LONG_TEXT).toLocaleString()} more characters)`);
  button.addEventListener('click', () => { shown.textContent = text; button.remove(); });
  el.append(shown, h('div', {}, button));
  return el;
}

// JSON text with keys, strings, numbers and literals in different colours.
function jsonBlock(value) {
  const pre = h('pre', {class: 'code'});
  const text = pretty(value) ?? 'null';
  if (typeof value === 'string' || text.length > 300000) { pre.textContent = text; return pre; }
  const re = /("(?:\\.|[^"\\])*")(\s*:)?|\b(?:true|false|null)\b|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?/g;
  let last = 0, m;
  while ((m = re.exec(text))) {
    if (m.index > last) pre.append(text.slice(last, m.index));
    pre.append(h('span', {class: m[1] ? (m[2] ? 'k' : 's') : (/^[tfn]/.test(m[0]) ? 'l' : 'n')}, m[1] || m[0]));
    if (m[2]) pre.append(m[2]);
    last = re.lastIndex;
  }
  pre.append(text.slice(last));
  return pre;
}

// A folded block whose content is built when it is first opened.
function fold(cls, summary, build, open) {
  const d = h('details', {class: cls}, h('summary', {}, summary));
  let done = false;
  const fill = () => { if (!done) { done = true; d.append(build()); mark(d); } };
  d.addEventListener('toggle', () => { if (d.open) fill(); });
  if (open) { d.open = true; fill(); }
  return d;
}

function tree(value, label) {
  if (value === null || typeof value !== 'object') {
    const text = typeof value === 'string' ? JSON.stringify(value) : String(value);
    const cls = typeof value === 'string' ? 's' : typeof value === 'number' ? 'n' : 'l';
    const shown = h('span', {class: cls}, text.length > 400 ? text.slice(0, 400) + '…' : text);
    const row = h('div', {class: 'leaf'}, label !== undefined ? [h('span', {class: 'k'}, String(label)), ': '] : null, shown);
    if (text.length > 400) {
      const button = h('button', {class: 'more', type: 'button'}, `Show all (${size(text.length)})`);
      button.addEventListener('click', () => { shown.textContent = typeof value === 'string' ? value : text; button.remove(); });
      row.append(' ', button);
    }
    return row;
  }
  const keys = Array.isArray(value) ? value.map((_, i) => i) : Object.keys(value);
  const meta = Array.isArray(value) ? `[${keys.length}]` : `{${keys.length}}`;
  const summary = [label !== undefined ? h('span', {class: 'k'}, String(label)) : 'task', h('span', {class: 'meta'}, meta)];
  return fold('tree-node', summary, () => {
    const box = h('div', {class: 'tree-children'});
    for (const k of keys.slice(0, 400)) box.append(tree(value[k], k));
    if (keys.length > 400) box.append(h('div', {class: 'leaf'}, `… ${keys.length - 400} more`));
    return box;
  }, label === undefined);
}

function mark(root) {
  if (!NEEDLE) return;
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
    acceptNode: (n) => n.parentElement.closest('mark, button, summary, .tree') ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT,
  });
  const nodes = [];
  while (walker.nextNode() && nodes.length < 3000) if (has(walker.currentNode.nodeValue)) nodes.push(walker.currentNode);
  let budget = 600;
  for (const node of nodes) {
    let rest = node;
    while (budget > 0) {
      const at = rest.nodeValue.toLowerCase().indexOf(NEEDLE);
      if (at < 0) break;
      const hit = rest.splitText(at);
      rest = hit.splitText(NEEDLE.length);
      hit.replaceWith(h('mark', {}, hit.nodeValue));
      budget -= 1;
    }
  }
}

function section(title, count, ...children) {
  return h('div', {class: 'section'}, h('h3', {}, title, count !== null && count !== undefined ? h('span', {class: 'n'}, String(count)) : null), ...children);
}
const prose = (text, cls) => longText(text, 'prose' + (cls ? ' ' + cls : ''));
const lower = (s) => String(s).toLowerCase();
const VERIFIER = {DB: 'Database state', FINAL_RESPONSE: 'Final response', TRAJECTORY: 'Trajectory'};

function rubricRows(rubrics) {
  const table = h('table', {class: 'rubrics'});
  list(rubrics).forEach((r, i) => {
    const kind = r.rubric_verifier ? (VERIFIER[r.rubric_verifier] || r.rubric_verifier) : '';
    table.append(h('tr', {class: r.applicable === false ? 'off' : null},
      h('td', {class: 'num'}, String(i + 1)),
      h('td', {}, str(r.rubric) || pretty(r)),
      h('td', {class: 'kind'}, kind ? h('span', {class: 'tag'}, kind) : null, r.applicable === false ? h('span', {class: 'tag'}, 'Not applicable') : null)));
  });
  return table;
}

function taskPanel(task) {
  const sim = isObj(task.user_simulation_metadata) ? task.user_simulation_metadata : {};
  const env = isObj(task.environment_config) ? task.environment_config : {};
  const props = isObj(task.task_properties) ? task.task_properties : {};
  const instruction = isObj(env.developer_instruction) ? env.developer_instruction : {};
  const out = [];
  if (str(sim.query)) out.push(section('User query', null, prose(sim.query, 'query')));
  if (str(sim.global_context_variables)) out.push(section('Context given with the query', null, h('pre', {class: 'code'}, sim.global_context_variables)));
  const goals = list(sim.user_goals);
  if (goals.length) {
    out.push(section('User goals', goals.length,
      h('p', {class: 'note'}, 'Multi-turn task: a user simulator answers the agent according to these goals.'),
      h('div', {class: 'items'}, goals.map((g, i) => h('div', {class: 'item'},
        h('div', {class: 'item-head'}, `Goal ${i + 1}`),
        longText(str(g.goal) || pretty(g), 'item-text'),
        str(g.hidden_information) ? fold('sub', 'Information only the user simulator knows', () => h('div', {class: 'item-text', style: 'margin-top:8px'}, g.hidden_information), has(g.hidden_information)) : null)))));
  }
  const chunks = list(instruction.developer_instruction_chunks);
  if (chunks.length) {
    out.push(section('Developer instructions', chunks.length, h('div', {class: 'items'}, chunks.map((c) => {
      const rubrics = list(c.rubrics);
      return h('div', {class: 'item' + (c.applicable === false ? ' off' : '')},
        h('div', {class: 'item-head'}, str(c.id) ? h('span', {class: 'mono'}, c.id) : null,
          c.applicable === false ? h('span', {class: 'tag'}, 'Not applicable to this task') : null,
          list(c.labels).map((l) => h('span', {class: 'tag'}, pretty(l)))),
        h('div', {class: 'item-text'}, str(c.instruction) || pretty(c)),
        rubrics.length ? fold('sub', `Rubrics for this instruction (${rubrics.length})`, () => h('div', {style: 'margin-top:8px'}, rubricRows(rubrics)), rubrics.some((r) => has(r.rubric))) : null);
    }))));
  } else if (str(instruction.instruction_text).trim()) {
    out.push(section('Developer instructions', null, prose(instruction.instruction_text)));
  }
  if (str(sim.expected_outcome)) out.push(section('Expected outcome', null, prose(sim.expected_outcome)));
  const about = [];
  const add = (label, value) => { if (value !== undefined && value !== null && value !== '') about.push(h('dt', {}, label), h('dd', {}, typeof value === 'string' ? value : value)); };
  add('Scenario', [str(props.scenario_name), str(props.scenario_type)].filter(Boolean).join(' · '));
  add('Category', [str(props.task_category), isObj(props.sub_task_category) ? str(props.sub_task_category.sub_task_details) : ''].filter(Boolean).join(' · '));
  if (list(props.main_capabilities).length) add('Main capabilities', h('span', {}, list(props.main_capabilities).map((c) => [h('span', {class: 'tag'}, lower(c).replaceAll('_', ' ')), ' '])));
  if (list(props.target_capabilities).length) add('Target capabilities', h('span', {}, list(props.target_capabilities).map((c) => [h('span', {class: 'tag', title: [c.l1_category, c.l2_category].filter(Boolean).join(' › ')}, str(c.name) || str(c.id) || pretty(c)), ' '])));
  add('Why these capabilities', str(props.target_capabilities_explanation));
  add('Task motivation', str(props.task_motivation));
  add('User narrative', str(props.user_narrative));
  add('Backstory', str(props.backstory));
  if (about.length) out.push(section('About this task', null, h('dl', {class: 'kv'}, about)));
  if (!out.length) out.push(h('p', {class: 'note'}, 'This task has none of the fields shown here. See the Raw JSON tab.'));
  return out;
}

const ROLE = {AGENT: 'Agent', USER: 'User', SYSTEM: 'System', DEVELOPER: 'Developer'};

function stepNode(step, counter) {
  const row = (cls, label, sub, body) => h('div', {class: 'step ' + cls}, h('div', {class: 'step-label'}, h('b', {}, label), sub || ''), body);
  if (isObj(step.function_call)) {
    counter.calls += 1;
    const name = str(step.function_call.name);
    const dot = name.indexOf('.');
    const args = step.function_call.arguments;
    return row('call', 'Tool call', '#' + counter.calls, h('div', {class: 'bubble'},
      h('div', {class: 'call-name'}, dot > 0 ? [h('span', {class: 'ns'}, name.slice(0, dot + 1)), name.slice(dot + 1)] : name),
      args === undefined || (isObj(args) && !Object.keys(args).length) ? h('div', {class: 'note', style: 'margin:0'}, 'No arguments') : jsonBlock(args)));
  }
  if (isObj(step.function_call_response)) {
    const res = step.function_call_response;
    const value = isObj(res.arguments) && 'result' in res.arguments ? res.arguments.result : res.arguments;
    const text = value === undefined ? '' : pretty(value);
    return row('result', 'Result', '', fold('bubble', [h('span', {class: 'mono'}, str(res.name)), h('span', {class: 'tag-meta'}, text ? size(text.length) : 'empty')], () => text ? jsonBlock(value) : h('div', {class: 'note'}, 'No content'), has(text)));
  }
  if (isObj(step.code)) {
    const code = str(step.code.code), output = str(step.code.code_output);
    return row('code', 'Code', '', h('div', {class: 'bubble'}, h('pre', {class: 'code'}, code),
      output ? fold('sub', `Output (${size(output.length)})`, () => h('pre', {class: 'code', style: 'margin-top:8px'}, output), has(output)) : null));
  }
  if (isObj(step.thought)) {
    const text = str(step.thought.content);
    return row('thought', 'Reasoning', '', fold('bubble', text.split('\n')[0].replaceAll('*', '').slice(0, 110) || 'Reasoning', () => h('div', {}, text), has(text)));
  }
  if (isObj(step.text)) {
    const role = ROLE[step.text.role];
    return row(role ? lower(step.text.role) : 'system', role || 'System', '', longText(str(step.text.content), 'bubble'));
  }
  return row('system', 'Step', '', jsonBlock(step));
}

function referencePanel(task) {
  const trajectories = list(task.gold_trajectories);
  const verification = isObj(task.verification) ? task.verification : {};
  const out = [];
  if (str(verification.reference_response)) out.push(section('Reference final response', null, prose(verification.reference_response)));
  if (!trajectories.length) out.push(h('p', {class: 'note'}, 'This task has no reference trajectory.'));
  trajectories.forEach((trajectory, i) => {
    const steps = list(trajectory.steps);
    const counter = {calls: 0};
    const nodes = steps.map((s) => stepNode(isObj(s) ? s : {}, counter));
    const box = h('div', {class: 'steps'}, nodes);
    const toggle = h('button', {class: 'more', type: 'button', style: 'margin:0'}, 'Open all results and reasoning');
    toggle.addEventListener('click', () => {
      const open = toggle.dataset.open !== '1';
      box.querySelectorAll('details.bubble').forEach((d) => { d.open = open; });
      toggle.dataset.open = open ? '1' : '';
      toggle.textContent = open ? 'Close all results and reasoning' : 'Open all results and reasoning';
    });
    out.push(section(trajectories.length > 1 ? `Reference trajectory ${i + 1}` : 'Reference trajectory', null,
      h('div', {class: 'toolbar'}, `${steps.length} steps · ${counter.calls} tool calls`, toggle), box));
  });
  return out;
}

function verificationPanel(task) {
  const v = isObj(task.verification) ? task.verification : {};
  const out = [];
  const rubrics = list(v.rubrics);
  if (rubrics.length) out.push(section('Rubrics', rubrics.length, rubricRows(rubrics)));
  if (str(v.final_answer_rubrics_text)) out.push(section('Final response rubrics', null, prose(v.final_answer_rubrics_text)));
  if (str(v.assertion_code)) out.push(section('Assertion code', null, fold('fold', ['Python checks on the final database state', h('span', {class: 'n'}, size(v.assertion_code.length))], () => h('pre', {class: 'code'}, v.assertion_code), has(v.assertion_code))));
  if (v.gold_db_diff) {
    let diff = v.gold_db_diff;
    if (typeof diff === 'string') { try { diff = JSON.parse(diff); } catch (e) { /* Shown as text. */ } }
    const count = Array.isArray(diff) ? `${diff.length} changed paths` : size(pretty(diff).length);
    out.push(section('Reference database changes', null, fold('fold', ['Difference between the initial and the reference final state', h('span', {class: 'n'}, count)], () => jsonBlock(diff), false)));
  }
  if (!out.length) out.push(h('p', {class: 'note'}, 'This task has no verification fields.'));
  return out;
}

function environmentPanel(task) {
  const env = isObj(task.environment_config) ? task.environment_config : {};
  const init = isObj(env.initialization) ? env.initialization : {};
  const services = list(env.available_services).map((s) => isObj(s) ? str(s.connector) : '').filter(Boolean);
  const out = [];
  if (services.length) out.push(section('Connected services', services.length, h('div', {class: 'chips', style: 'margin:0'}, services.map((s) => h('span', {class: 'tag conn'}, lower(s))))));
  if (str(init.setup_code)) out.push(section('Initial state', null, fold('fold', ['Setup code that loads the services’ databases', h('span', {class: 'n'}, size(init.setup_code.length))], () => h('pre', {class: 'code'}, init.setup_code), false)));
  if (str(init.install_dependencies_and_clone_repos_code)) out.push(section('Dependency installation', null, h('pre', {class: 'code'}, init.install_dependencies_and_clone_repos_code)));
  if (str(task.contamination_canary)) out.push(section('Contamination canary', null, h('pre', {class: 'code'}, task.contamination_canary)));
  if (!out.length) out.push(h('p', {class: 'note'}, 'This task has no environment fields.'));
  return out;
}

function renderTask(body, task, index) {
  const count = (v) => list(v).length || null;
  const v = isObj(task.verification) ? task.verification : {};
  const first = list(task.gold_trajectories)[0];
  const tabs = [
    ['Task', null, () => taskPanel(task)],
    ['Reference answer', isObj(first) ? count(first.steps) : null, () => referencePanel(task)],
    ['Verification', count(v.rubrics), () => verificationPanel(task)],
    ['Environment', null, () => environmentPanel(task)],
    ['Raw JSON', null, () => [h('div', {class: 'toolbar'}, h('a', {class: 'ghost', href: `/api/task/${index}`, download: `${str(task.task_id) || 'task'}.json`}, 'Download JSON')), h('div', {class: 'tree'}, tree(task))]],
  ];
  const bar = h('div', {class: 'tabs', role: 'tablist'});
  const panel = h('div', {class: 'panel', role: 'tabpanel'});
  const built = new Map();
  const show = (i) => {
    [...bar.children].forEach((b, j) => b.setAttribute('aria-selected', j === i ? 'true' : 'false'));
    if (!built.has(i)) { const box = h('div', {}, tabs[i][2]()); mark(box); built.set(i, box); }
    panel.replaceChildren(built.get(i));
  };
  tabs.forEach(([label, n], i) => {
    const b = h('button', {class: 'tab', type: 'button', role: 'tab'}, label, n ? h('span', {class: 'n'}, String(n)) : null);
    b.addEventListener('click', () => show(i));
    bar.append(b);
  });
  body.replaceChildren(bar, panel);
  show(0);
}

document.querySelectorAll('.task').forEach((card) => {
  const head = card.querySelector('.task-head');
  const body = card.querySelector('.task-body');
  let state = 'new';
  head.addEventListener('click', async () => {
    const open = card.classList.toggle('open');
    head.setAttribute('aria-expanded', open ? 'true' : 'false');
    body.hidden = !open;
    if (!open || state !== 'new') return;
    state = 'loading';
    body.replaceChildren(h('div', {class: 'loading'}, 'Loading task…'));
    try {
      const response = await fetch(`/api/task/${card.dataset.index}`);
      if (!response.ok) throw new Error(`The server answered ${response.status}`);
      renderTask(body, await response.json(), card.dataset.index);
      state = 'done';
    } catch (error) {
      state = 'new';
      body.replaceChildren(h('div', {class: 'failed'}, `The task could not be loaded: ${error.message}. Close and open it to try again.`));
    }
  });
});

// Filters apply as soon as a choice changes; the search box applies on Enter.
const form = document.getElementById('filters');
const connectors = form.querySelector('.connectors');
form.addEventListener('change', (event) => {
  if (!event.target.matches('select, input[type="checkbox"]')) return;
  try { sessionStorage.setItem('multiverse_connectors_open', connectors.open ? '1' : ''); } catch (e) { /* Works without storage. */ }
  form.requestSubmit();
});
try { if (sessionStorage.getItem('multiverse_connectors_open') === '1') connectors.open = true; } catch (e) { /* Works without storage. */ }
connectors.addEventListener('toggle', () => { try { sessionStorage.setItem('multiverse_connectors_open', connectors.open ? '1' : ''); } catch (e) { /* Works without storage. */ } });

const themeButton = document.getElementById('theme-toggle');
const paintTheme = () => { themeButton.textContent = document.documentElement.dataset.theme === 'light' ? 'Dark theme' : 'Light theme'; };
themeButton.addEventListener('click', () => {
  const next = document.documentElement.dataset.theme === 'light' ? 'dark' : 'light';
  document.documentElement.dataset.theme = next;
  try { localStorage.setItem('multiverse_theme', next); } catch (e) { /* The toggle also works without browser storage. */ }
  paintTheme();
});
paintTheme();
"""


HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Task browser · MultiVerse</title>
<link rel="icon" type="image/png" sizes="32x32" href="/favicon-32.png">
<link rel="icon" type="image/svg+xml" href="/favicon.svg">
<script>try { if (localStorage.getItem('multiverse_theme') === 'light') document.documentElement.dataset.theme = 'light'; } catch (e) {}</script>
<style>{{ style | safe }}</style>
</head>
<body data-search="{{ filters.search }}">
<header class="top">
  <div class="brand">
    <img class="brand-mark" src="/favicon.svg" width="38" height="38" alt="" onerror="this.remove()">
    <div><div class="brand-name">MultiVerse</div><h1>Task browser</h1></div>
  </div>
  <div class="context">
    <span class="context-label">Dataset · {{ total }} task{{ '' if total == 1 else 's' }}</span>
    <span class="context-value" title="{{ dataset }}">{{ dataset or 'No dataset loaded' }}</span>
  </div>
  <button class="ghost" type="button" id="theme-toggle">Light theme</button>
</header>
<main>
  <form class="filters" method="get" id="filters">
    <div class="filter-row">
      <label class="field grow"><span>Search</span>
        <input type="search" name="search" value="{{ filters.search }}" placeholder="Search every field of the tasks, then press Enter">
      </label>
      <label class="field"><span>Turn type</span>
        <select name="turn_type">
          <option value="">All</option>
          <option value="st" {{ 'selected' if filters.turn_type == 'st' }}>Single-turn</option>
          <option value="mt" {{ 'selected' if filters.turn_type == 'mt' }}>Multi-turn</option>
        </select>
      </label>
      <label class="field"><span>Developer instructions</span>
        <select name="instructions">
          <option value="">All</option>
          <option value="yes" {{ 'selected' if filters.instructions == 'yes' }}>With</option>
          <option value="no" {{ 'selected' if filters.instructions == 'no' }}>Without</option>
        </select>
      </label>
      <label class="field"><span>Reference answer</span>
        <select name="reference">
          <option value="">All</option>
          <option value="yes" {{ 'selected' if filters.reference == 'yes' }}>With</option>
          <option value="no" {{ 'selected' if filters.reference == 'no' }}>Without</option>
        </select>
      </label>
      <div class="field buttons">
        <button class="primary" type="submit">Apply</button>
        <a class="ghost" href="/">Reset</a>
      </div>
    </div>
    <details class="connectors" {{ 'open' if filters.connectors }}>
      <summary>Connectors
        <span class="pill {{ 'on' if filters.connectors }}">{{ filters.connectors | length ~ ' selected' if filters.connectors else 'any' }}</span>
        <span class="hint">A task is listed when it uses every selected connector</span>
      </summary>
      <div class="chips">
        {% for connector in connectors %}
        <label class="chip">
          <input type="checkbox" name="connector" value="{{ connector.name }}" {{ 'checked' if connector.selected }}>
          <span>{{ connector.label }}</span><span class="chip-count">{{ connector.count }}</span>
        </label>
        {% endfor %}
      </div>
    </details>
  </form>

  <p class="result-line">
    {% if showing %}
    Showing <b>{{ first }}–{{ last }}</b> of <b>{{ showing }}</b> matching task{{ '' if showing == 1 else 's' }}{% if showing != total %} ({{ total }} in the dataset){% endif %}
    {% else %}
    No task matches these filters ({{ total }} in the dataset)
    {% endif %}
  </p>

  <div class="tasks">
    {% for task in tasks %}
    <article class="task" data-index="{{ task.index }}">
      <button class="task-head" type="button" aria-expanded="false">
        <span class="chev">▶</span>
        <span class="task-line">
          <span class="task-title">{{ task.name or task.task_id }}</span>
          {% if task.name %}<span class="task-id">{{ task.task_id }}</span>{% endif %}
        </span>
        {% if task.query %}<span class="task-query">{{ task.query }}</span>{% endif %}
        <span class="task-tags">
          <span class="tag turn">{{ 'Multi-turn' if task.is_mt else 'Single-turn' }}</span>
          {% if task.has_instruction %}<span class="tag instr">{{ task.instruction_count ~ ' developer instruction' ~ ('' if task.instruction_count == 1 else 's') if task.instruction_count else 'Developer instructions' }}</span>{% endif %}
          {% for connector in task.connectors %}<span class="tag conn">{{ connector | lower }}</span>{% endfor %}
          <span class="tag-meta">{% if task.has_reference %}Reference answer{% if task.tool_calls is not none %}: {{ task.tool_calls }} tool call{{ '' if task.tool_calls == 1 else 's' }}{% endif %}{% else %}No reference answer{% endif %}{% if task.rubric_count %} · {{ task.rubric_count }} rubric{{ '' if task.rubric_count == 1 else 's' }}{% endif %}</span>
        </span>
      </button>
      <div class="task-body" hidden></div>
    </article>
    {% else %}
    <div class="empty">Change or reset the filters to see tasks.</div>
    {% endfor %}
  </div>

  {% if pages | length > 1 %}
  <nav class="pagination" aria-label="Pages">
    {% if previous_url %}<a href="{{ previous_url }}">‹ Previous</a>{% endif %}
    {% for item in pages %}
      {% if item.gap %}<span>…</span>
      {% elif item.current %}<span class="current" aria-current="page">{{ item.number }}</span>
      {% else %}<a href="{{ item.url }}">{{ item.number }}</a>{% endif %}
    {% endfor %}
    {% if next_url %}<a href="{{ next_url }}">Next ›</a>{% endif %}
  </nav>
  {% endif %}
</main>
<script>{{ script | safe }}</script>
</body>
</html>
"""


def load_tasks(dataset: str | None = None) -> list:
  """Load tasks from an explicit dataset reference."""
  if not dataset:
    raise ValueError("No bundled default dataset; pass --input")
  from multiverse.benchmark import tasks as sample_extraction

  try:
    return sample_extraction.parse_samples(dataset)
  except FileNotFoundError:
    print(f"Dataset not found at {dataset}.")
    return []


def _mapping(value) -> dict:
  return value if isinstance(value, dict) else {}


def _sequence(value) -> list:
  return value if isinstance(value, list) else []


def is_multiturn(task: dict) -> bool:
  """Check if a task is multi-turn: it has user goals."""
  user_sim = _mapping(task.get("user_simulation_metadata"))
  return bool(user_sim.get("user_goals", []))


def has_golden_answer(task: dict) -> bool:
  return bool(task.get("gold_trajectories"))


def has_instruction(task: dict) -> bool:
  env_config = _mapping(task.get("environment_config"))
  dev_instr = _mapping(env_config.get("developer_instruction"))
  instr_text = dev_instr.get("instruction_text", "")
  return bool(isinstance(instr_text, str) and instr_text.strip())


def get_tools_needed(task: dict) -> list:
  """Extract the connector names of the task's available services."""
  env_config = _mapping(task.get("environment_config"))
  return [
      service.get("connector", "")
      for service in _sequence(env_config.get("available_services"))
      if isinstance(service, dict) and service.get("connector")
  ]


def summarize_task(index: int, task: dict) -> dict:
  """Return what the list shows for one task, without the task's content."""
  properties = _mapping(task.get("task_properties"))
  user_sim = _mapping(task.get("user_simulation_metadata"))
  env_config = _mapping(task.get("environment_config"))
  instruction = _mapping(env_config.get("developer_instruction"))
  trajectories = _sequence(task.get("gold_trajectories"))
  query = user_sim.get("query")
  query = " ".join(query.split()) if isinstance(query, str) else ""
  if len(query) > QUERY_PREVIEW_CHARS:
    query = query[:QUERY_PREVIEW_CHARS].rstrip() + "…"
  tool_calls = None
  if trajectories and isinstance(trajectories[0], dict):
    try:
      tool_calls = int(trajectories[0].get("tool_call_count"))
    except (TypeError, ValueError):
      tool_calls = None
  name = properties.get("task_name")
  return {
      "index": index,
      "task_id": task.get("task_id") or "Unknown ID",
      "name": name if isinstance(name, str) else "",
      "query": query,
      "is_mt": is_multiturn(task),
      "has_reference": has_golden_answer(task),
      "has_instruction": has_instruction(task),
      "instruction_count": len(
          _sequence(instruction.get("developer_instruction_chunks"))
      ),
      "connectors": get_tools_needed(task),
      "tool_calls": tool_calls,
      "rubric_count": len(
          _sequence(_mapping(task.get("verification")).get("rubrics"))
      ),
  }


def task_summaries() -> list:
  """Return the list entries of the loaded tasks, built once per dataset."""
  if _SUMMARY_CACHE["tasks"] is not TASKS or _SUMMARY_CACHE["count"] != len(
      TASKS
  ):
    _SUMMARY_CACHE["summaries"] = [
        summarize_task(index, _mapping(task))
        for index, task in enumerate(TASKS)
    ]
    _SUMMARY_CACHE["tasks"] = TASKS
    _SUMMARY_CACHE["count"] = len(TASKS)
  return _SUMMARY_CACHE["summaries"]


def filter_summaries(summaries: list, filters: dict) -> list:
  """Return the entries that pass every filter, in dataset order."""
  wanted = set(filters["connectors"])
  needle = filters["search"].lower()
  selected = []
  for summary in summaries:
    if filters["turn_type"] == "mt" and not summary["is_mt"]:
      continue
    if filters["turn_type"] == "st" and summary["is_mt"]:
      continue
    if filters["reference"] == "yes" and not summary["has_reference"]:
      continue
    if filters["reference"] == "no" and summary["has_reference"]:
      continue
    if filters["instructions"] == "yes" and not summary["has_instruction"]:
      continue
    if filters["instructions"] == "no" and summary["has_instruction"]:
      continue
    if wanted and not wanted <= set(summary["connectors"]):
      continue
    # The search reads the whole task, so it runs last and only on the tasks
    # the cheaper filters kept.
    if needle:
      text = json.dumps(TASKS[summary["index"]], ensure_ascii=False)
      if needle not in text.lower():
        continue
    selected.append(summary)
  return selected


def _page_number(value) -> int:
  try:
    return int(value)
  except (TypeError, ValueError):
    return 1


def _page_items(page: int, total_pages: int, url_for_page) -> list:
  """Return the page links: the ends, the pages around the current one."""
  items = []
  previous = 0
  for number in range(1, total_pages + 1):
    if not (number <= 2 or number > total_pages - 2 or abs(number - page) <= 2):
      continue
    if number - previous > 1:
      items.append({"gap": True})
    items.append({
        "gap": False,
        "number": number,
        "current": number == page,
        "url": url_for_page(number),
    })
    previous = number
  return items


@app.route("/")
def index():
  filters = {
      "turn_type": request.args.get("turn_type", ""),
      "reference": request.args.get("reference", ""),
      "instructions": request.args.get("instructions", ""),
      "connectors": request.args.getlist("connector"),
      "search": request.args.get("search", "").strip(),
  }
  summaries = task_summaries()
  matching = filter_summaries(summaries, filters)

  showing = len(matching)
  total_pages = max(1, (showing + PER_PAGE - 1) // PER_PAGE)
  page = max(1, min(_page_number(request.args.get("page")), total_pages))
  start = (page - 1) * PER_PAGE
  page_tasks = matching[start : start + PER_PAGE]

  query = [
      (key, filters[key])
      for key in ("search", "turn_type", "instructions", "reference")
      if filters[key]
  ]
  query += [("connector", name) for name in filters["connectors"]]

  def url_for_page(number: int) -> str:
    return "?" + urlencode(query + [("page", number)])

  counts = {}
  for summary in summaries:
    for name in summary["connectors"]:
      counts[name] = counts.get(name, 0) + 1
  connectors = [
      {
          "name": name,
          "label": name.lower(),
          "count": counts[name],
          "selected": name in filters["connectors"],
      }
      for name in sorted(counts)
  ]

  return render_template_string(
      HTML_TEMPLATE,
      style=PAGE_STYLE,
      script=PAGE_SCRIPT,
      dataset=DATASET,
      tasks=page_tasks,
      total=len(summaries),
      showing=showing,
      first=start + 1,
      last=start + len(page_tasks),
      filters=filters,
      connectors=connectors,
      pages=_page_items(page, total_pages, url_for_page),
      previous_url=url_for_page(page - 1) if page > 1 else "",
      next_url=url_for_page(page + 1) if page < total_pages else "",
  )


@app.route("/api/task/<int:index>")
def task_json(index: int):
  """Return one task in the dataset's own field order."""
  if index >= len(TASKS):
    abort(404)
  return app.response_class(
      json.dumps(TASKS[index], ensure_ascii=False),
      mimetype="application/json",
  )


@app.route("/favicon.svg", defaults={"name": "favicon.svg"})
@app.route("/favicon-32.png", defaults={"name": "favicon-32.png"})
def favicon(name: str):
  path = os.path.join(STATIC_DIR, name)
  if not os.path.isfile(path):
    abort(404)
  return send_file(path, mimetype=FAVICONS[name], max_age=3600)


def run_server(
    host: str = "127.0.0.1",
    port: int = 5000,
    dataset: str | None = None,
):
  """Run the sample viewer for an explicit dataset reference."""
  global TASKS, DATASET

  print(f"Loading {dataset}...")
  TASKS = load_tasks(dataset=dataset)
  DATASET = dataset or ""
  print(f"Loaded {len(TASKS)} tasks")

  print(f"\nStarting server at http://{host}:{port}")
  app.run(host=host, port=port, debug=False)


def main():
  parser = argparse.ArgumentParser(
      description="Web UI for viewing MultiVerse tasks."
  )
  parser.add_argument("--port", type=int, default=5000, help="Port to run on")
  parser.add_argument("--host", default="127.0.0.1", help="Host to bind to")
  parser.add_argument(
      "--input",
      dest="input_path",
      required=True,
      help=(
          "Dataset reference: a Parquet task file, a directory with the"
          " Parquet files of one setting, or"
          " hf://datasets/<repository>[@<revision>]/<path>."
      ),
  )
  args = parser.parse_args()

  run_server(args.host, args.port, dataset=args.input_path)


if __name__ == "__main__":
  main()
