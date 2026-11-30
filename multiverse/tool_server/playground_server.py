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

"""Playground server that exposes the API tools over HTTP."""

from contextlib import asynccontextmanager
import importlib
import logging
import os
import sys
from typing import Any
from typing import Dict
from typing import List
from typing import Optional

from fastapi import Body
from fastapi import FastAPI
from fastapi import HTTPException
from fastapi.openapi.docs import get_redoc_html
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import FileResponse
from fastapi.responses import HTMLResponse
from fastapi.responses import RedirectResponse
from multiverse_cli.release import get_api_version
from multiverse_cli.release import normalize_api_version
from multiverse_cli.release import validate_image_api_identity

from multiverse.tool_server.serving import discover_tools_from_code
from multiverse.tool_server.serving import json_schema_to_pydantic
from multiverse.tool_server.serving import params_to_kwargs

# Setup logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("api_server")

# The port the pages are reached on. In a container the server always listens
# on 8000 and the CLI publishes it on the port the user chose, which it passes
# in this variable so that the banner names a URL that works.
PUBLIC_PORT_ENV = "MULTIVERSE_PLAYGROUND_PORT"

# The favicon of the playground: the MultiVerse mark on an orange tile. Each
# web page of the repository has a tile of its own color and a tab title that
# starts with its own name, so that browser tabs can be told apart (the colors
# are listed in visualizer/branding/README.md).
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
FAVICONS = {
    "favicon.svg": "image/svg+xml",
    "favicon-32.png": "image/png",
    "favicon.ico": "image/x-icon",
}
PLAYGROUND_TITLE = "API playground · MultiVerse"
REFERENCE_TITLE = "API reference · MultiVerse"


@asynccontextmanager
async def lifespan(app: FastAPI):
  # Startup: Print banner
  port = os.environ.get(PUBLIC_PORT_ENV, "8000")
  print("\n" + "=" * 60, flush=True)
  print("MULTIVERSE PLAYGROUND IS READY", flush=True)
  print(f"Playground:    http://localhost:{port}/playground", flush=True)
  print(f"API reference: http://localhost:{port}/docs", flush=True)
  print("=" * 60 + "\n", flush=True)
  yield


app = FastAPI(
    title="MultiVerse API Playground",
    description=(
        "Reference for the HTTP endpoints of the MultiVerse simulated"
        " services. To call tools with a form, open /playground."
    ),
    lifespan=lifespan,
    # The two reference pages are served below with the playground's own tab
    # title and favicon in place of the framework's.
    docs_url=None,
    redoc_url=None,
)


@app.get("/docs", include_in_schema=False)
def get_api_reference():
  return get_swagger_ui_html(
      openapi_url=app.openapi_url,
      title=REFERENCE_TITLE,
      swagger_favicon_url="/playground/favicon.ico?v=5",
  )


@app.get("/redoc", include_in_schema=False)
def get_api_reference_redoc():
  return get_redoc_html(
      openapi_url=app.openapi_url,
      title=REFERENCE_TITLE,
      redoc_favicon_url="/playground/favicon.ico?v=5",
  )


# Global structure to hold API metadata for the custom UI
API_STRUCTURE = {}

# --- Custom UI Logic ---


def generate_json_example(schema: Dict[str, Any]) -> Dict[str, Any]:
  """Generates a dummy JSON object based on a JSON schema."""
  if not schema:
    return {}

  example = {}
  properties = schema.get("properties", {})

  for key, prop in properties.items():
    prop_type = prop.get("type")
    if prop_type == "string":
      example[key] = "string_value"
    elif prop_type == "integer":
      example[key] = 0
    elif prop_type == "number":
      example[key] = 0.0
    elif prop_type == "boolean":
      example[key] = False
    elif prop_type == "array":
      example[key] = []
    elif prop_type == "object":
      example[key] = generate_json_example(prop)
    else:
      example[key] = None
  return example


@app.get("/api/structure", tags=["System"])
def get_api_structure():
  return API_STRUCTURE


@app.get("/api/info", tags=["System"])
def get_api_info():
  """Return what the playground page shows about the served release."""
  return {
      "api_version": os.environ.get("MULTIVERSE_API_VERSION", ""),
      "toolsets": len(API_STRUCTURE),
      "tools": sum(len(entry["tools"]) for entry in API_STRUCTURE.values()),
  }


PLAYGROUND_STYLE = r"""
:root, :root[data-theme="dark"] {
  color-scheme: dark;
  --bg: #202126; --surface: #292b32; --raised: #34363f; --border: #454852;
  --text: #f1f2f5; --muted: #b8bcc8; --accent: #c4b8e8; --focus: #c4b8e833;
  --button-fill: #ded4f3; --button-ink: #3f3458; --button-hover: #e8dff7;
  --input: #24262d; --selection: #5e5476; --scrollbar: #676c7b;
  --success: #a3ebcf; --warning: #ffcea9; --info: #9ddcff; --danger: #ffb4cc;
  --ok-fill: #1f3a30; --bad-fill: #3d2530; --shadow: 0 12px 35px #00000050;
}
:root[data-theme="light"] {
  color-scheme: light;
  --bg: #f7f8fa; --surface: #ffffff; --raised: #f0f1f4; --border: #dadde4;
  --text: #30323b; --muted: #686d7b; --accent: #766092; --focus: #a78bc330;
  --button-fill: #ded4f3; --button-ink: #3f3458; --button-hover: #d2c5ec;
  --input: #ffffff; --selection: #e4dced; --scrollbar: #b9bec9;
  --success: #226a4e; --warning: #95501c; --info: #2f6690; --danger: #a42b55;
  --ok-fill: #e6f4ee; --bad-fill: #fbe9ef; --shadow: 0 12px 35px #21153f25;
}
* { box-sizing: border-box; scrollbar-width: thin; scrollbar-color: var(--scrollbar) transparent; }
html { font-size: 16px; }
body {
  margin: 0; background: var(--bg); color: var(--text); line-height: 1.5;
  font-family: 'Google Sans', ui-sans-serif, system-ui, -apple-system, 'Segoe UI', sans-serif;
}
::selection { background: var(--selection); }
button, input, textarea { font: inherit; color: inherit; }
button { cursor: pointer; }
:where(button, a, input, textarea, summary):focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
a { color: var(--accent); }
code, pre, textarea, .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }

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
.context-value { font-size: 14px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ghost {
  display: inline-flex; align-items: center; gap: 6px; padding: 8px 14px; border-radius: 8px; white-space: nowrap;
  border: 1px solid var(--border); background: transparent; color: var(--muted); font-size: 14px; text-decoration: none;
}
.ghost:hover { border-color: var(--accent); color: var(--accent); background: var(--raised); }
.ghost.small { padding: 4px 10px; font-size: 12.5px; border-radius: 6px; }
.primary { padding: 8px 20px; border-radius: 8px; border: 1px solid transparent; background: var(--button-fill); color: var(--button-ink); font-weight: 600; font-size: 14px; }
.primary:hover { background: var(--button-hover); }
.primary:disabled { opacity: .6; cursor: progress; }

.layout { display: grid; grid-template-columns: 290px minmax(0, 1fr); align-items: start; }
.side { position: sticky; top: 0; height: 100vh; overflow-y: auto; padding: 18px 14px 24px 20px; border-right: 1px solid var(--border); }
.side input {
  width: 100%; height: 38px; padding: 0 12px; border-radius: 8px; border: 1px solid var(--border);
  background: var(--input); color: var(--text); font-size: 14px; margin-bottom: 12px;
}
.side input::placeholder { color: var(--muted); opacity: .8; }
.side input:focus { border-color: var(--accent); box-shadow: 0 0 0 3px var(--focus); outline: none; }
.side-caption { font-size: 11px; font-weight: 700; letter-spacing: .07em; text-transform: uppercase; color: var(--muted); margin: 4px 6px 6px; }
.toolset { display: flex; align-items: center; justify-content: space-between; gap: 8px; width: 100%; padding: 7px 10px; border: 1px solid transparent; border-radius: 8px; background: transparent; text-align: left; font-size: 13.5px; color: var(--text); }
.toolset:hover { background: var(--raised); }
.toolset.active { background: var(--raised); border-color: var(--accent); color: var(--accent); }
.toolset .mono { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.count { font-size: 11.5px; color: var(--muted); flex-shrink: 0; }

main { padding: 22px 28px 72px; max-width: 1180px; min-width: 0; }
.view-head { display: flex; flex-wrap: wrap; align-items: center; gap: 10px 14px; margin-bottom: 16px; }
.view-head h2 { margin: 0; font-size: 22px; font-weight: 600; letter-spacing: -.01em; }
.view-head .sub { color: var(--muted); font-size: 14px; }
.view-head .spacer { flex: 1; }
.group-title { margin: 22px 0 8px; font-size: 13px; color: var(--muted); }
.group-title .mono { color: var(--text); font-size: 14px; }
.empty, .failed { padding: 40px 20px; text-align: center; color: var(--muted); background: var(--surface); border: 1px dashed var(--border); border-radius: 12px; }
.failed { color: var(--danger); }

.db { background: var(--surface); border: 1px solid var(--border); border-radius: 12px; padding: 14px 16px; margin-bottom: 16px; }
.db-head { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 12px; margin-bottom: 10px; }
.db-head h3, .block > h3 { margin: 0; font-size: 12px; font-weight: 700; letter-spacing: .07em; text-transform: uppercase; color: var(--muted); }
.db-head .sub { color: var(--muted); font-size: 12.5px; }
.db-head .spacer { flex: 1; }
.db-body { max-height: 460px; overflow: auto; padding: 10px 12px; background: var(--input); border: 1px solid var(--border); border-radius: 8px; }
.changes { margin-bottom: 10px; border: 1px solid var(--border); border-radius: 8px; overflow: hidden; }
.changes-title { padding: 7px 12px; font-size: 12.5px; color: var(--muted); background: var(--raised); }
.change { display: grid; grid-template-columns: 78px minmax(0, 1fr); gap: 10px; padding: 7px 12px; border-top: 1px solid var(--border); font-size: 12.5px; }
.change .path { font-family: ui-monospace, SFMono-Regular, Consolas, monospace; overflow-wrap: anywhere; }
.change .value { color: var(--muted); font-family: ui-monospace, SFMono-Regular, Consolas, monospace; white-space: pre-wrap; overflow-wrap: anywhere; }
.kind { font-size: 11.5px; padding: 1px 8px; border-radius: 999px; border: 1px solid var(--border); height: fit-content; text-align: center; }
.kind.added { color: var(--success); border-color: var(--success); }
.kind.removed { color: var(--danger); border-color: var(--danger); }
.kind.changed { color: var(--warning); border-color: var(--warning); }
.badge { font-size: 11.5px; padding: 1px 8px; border-radius: 999px; background: var(--raised); color: var(--warning); border: 1px solid var(--warning); }

.tool { background: var(--surface); border: 1px solid var(--border); border-radius: 12px; margin-bottom: 8px; overflow: hidden; }
.tool.open { border-color: var(--accent); box-shadow: var(--shadow); }
.tool-head { display: grid; grid-template-columns: 16px auto minmax(0, 1fr); align-items: baseline; gap: 12px; width: 100%; padding: 12px 16px; background: transparent; border: 0; text-align: left; }
.tool-head:hover { background: var(--raised); }
.chev { color: var(--muted); font-size: 11px; transition: transform .15s; }
.tool.open .chev { transform: rotate(90deg); }
.tool-name { font-family: ui-monospace, SFMono-Regular, Consolas, monospace; font-size: 14.5px; font-weight: 600; color: var(--accent); }
.tool-desc { font-size: 13.5px; color: var(--muted); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.tool.open .tool-desc { visibility: hidden; }
.tool-body { padding: 4px 18px 18px 44px; border-top: 1px solid var(--border); }
.block { margin-top: 16px; }
.block > h3 { margin-bottom: 8px; }
.block > h3 .n { font-weight: 400; letter-spacing: 0; text-transform: none; margin-left: 6px; }
.prose { white-space: pre-wrap; overflow-wrap: anywhere; font-size: 14.5px; line-height: 1.55; }
.more { margin-top: 6px; padding: 3px 10px; border-radius: 6px; border: 1px solid var(--border); background: transparent; color: var(--accent); font-size: 12.5px; }
.more:hover { background: var(--raised); }
.params { width: 100%; border-collapse: collapse; font-size: 13.5px; border: 1px solid var(--border); border-radius: 8px; overflow: hidden; }
.params td { padding: 8px 12px; border-top: 1px solid var(--border); vertical-align: top; overflow-wrap: anywhere; }
.params tr:first-child td { border-top: 0; }
.params td.p-name { width: 24%; font-family: ui-monospace, SFMono-Regular, Consolas, monospace; font-weight: 600; }
.params td.p-type { width: 18%; color: var(--info); font-family: ui-monospace, SFMono-Regular, Consolas, monospace; font-size: 12.5px; }
.params .extra { display: block; margin-top: 4px; color: var(--muted); font-size: 12.5px; }
.req { display: inline-block; margin-left: 6px; font-family: 'Google Sans', ui-sans-serif, system-ui, sans-serif; font-size: 11px; font-weight: 600; color: var(--warning); }
.none { color: var(--muted); font-size: 13.5px; }
.editor-bar { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-top: 8px; }
.editor-bar .spacer { flex: 1; }
.editor-bar .keys { color: var(--muted); font-size: 12px; }
textarea.args {
  width: 100%; min-height: 76px; padding: 10px 12px; border-radius: 8px; border: 1px solid var(--border);
  background: var(--input); color: var(--text); font-size: 13px; line-height: 1.5; resize: vertical; tab-size: 2;
}
textarea.args:focus { border-color: var(--accent); box-shadow: 0 0 0 3px var(--focus); outline: none; }
.problem { margin-top: 8px; color: var(--danger); font-size: 13px; }
.result { margin-top: 14px; border: 1px solid var(--border); border-radius: 8px; overflow: hidden; }
.result-head { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; padding: 7px 12px; font-size: 13px; background: var(--raised); }
.result.ok .result-head { background: var(--ok-fill); color: var(--success); }
.result.bad .result-head { background: var(--bad-fill); color: var(--danger); }
.result-head .sub { color: var(--muted); }
.result-head .spacer { flex: 1; }
.result-body { padding: 10px 12px; background: var(--input); max-height: 520px; overflow: auto; }
.result-body ul { margin: 0; padding-left: 20px; font-size: 13.5px; }
.result-body li { margin-bottom: 4px; }
.code { margin: 0; font-size: 12.5px; line-height: 1.5; white-space: pre-wrap; overflow-wrap: anywhere; }
.code .k { color: var(--accent); } .code .s { color: var(--success); } .code .n { color: var(--warning); } .code .l { color: var(--info); }

.tree { font-family: ui-monospace, SFMono-Regular, Consolas, monospace; font-size: 12.5px; line-height: 1.6; }
.tree summary { cursor: pointer; }
.tree .k { color: var(--accent); }
.tree .meta { color: var(--muted); margin-left: 6px; }
.tree-children { margin-left: 18px; padding-left: 10px; border-left: 1px solid var(--border); }
.leaf { white-space: pre-wrap; overflow-wrap: anywhere; padding-left: 14px; }
.leaf .s { color: var(--success); } .leaf .n { color: var(--warning); } .leaf .l { color: var(--info); }

@media (max-width: 860px) {
  .top { flex-wrap: wrap; gap: 12px 16px; padding: 14px 16px; }
  .context { order: 3; flex-basis: 100%; padding: 8px 0 0; border-left: 0; border-top: 1px solid var(--border); }
  .layout { grid-template-columns: 1fr; }
  .side { position: static; height: auto; max-height: 42vh; border-right: 0; border-bottom: 1px solid var(--border); padding: 14px 16px; }
  main { padding: 16px 16px 56px; }
  .tool-head { grid-template-columns: 16px minmax(0, 1fr); }
  .tool-desc { grid-column: 2; white-space: normal; }
  .tool.open .tool-desc { display: none; }
  .tool-body { padding: 4px 14px 16px; }
  .params td.p-name, .params td.p-type { width: auto; }
}
"""


PLAYGROUND_SCRIPT = r"""
const main = document.getElementById('main');
const nav = document.getElementById('toolsets');
const filter = document.getElementById('filter');
const LONG_TEXT = 900;
const MAX_MATCHES = 150;
let structure = {};
let current = null;
// Per toolset: the database last fetched, and the changes of the last call.
const databases = new Map();

function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === false || v === null || v === undefined) continue;
    if (k === 'class') el.className = v; else el.setAttribute(k, v === true ? '' : v);
  }
  for (const c of children.flat()) if (c !== null && c !== undefined && c !== false) el.append(c);
  return el;
}
const isObj = (v) => v !== null && typeof v === 'object' && !Array.isArray(v);
const pretty = (v) => typeof v === 'string' ? v : JSON.stringify(v, null, 2);
const size = (n) => n > 1048576 ? (n / 1048576).toFixed(1) + ' MB' : n > 1024 ? Math.round(n / 1024) + ' KB' : n + ' B';
const firstLine = (text) => String(text || '').split('\n')[0];
const plural = (n, word, many) => `${n} ${n === 1 ? word : many || word + 's'}`;

function longText(text, cls) {
  const el = h('div', {class: cls});
  if (text.length <= LONG_TEXT) { el.textContent = text; return el; }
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

// A tree whose branches are built when they are first opened, so that a large
// database costs nothing until it is read.
function tree(value, label, open) {
  if (value === null || typeof value !== 'object') {
    const text = typeof value === 'string' ? JSON.stringify(value) : String(value);
    const cls = typeof value === 'string' ? 's' : typeof value === 'number' ? 'n' : 'l';
    const shown = h('span', {class: cls}, text.length > 400 ? text.slice(0, 400) + '…' : text);
    const row = h('div', {class: 'leaf'}, label !== undefined ? [h('span', {class: 'k'}, String(label)), ': '] : null, shown);
    if (text.length > 400) {
      const button = h('button', {class: 'more', type: 'button'}, `Show all (${size(text.length)})`);
      button.addEventListener('click', () => { shown.textContent = text; button.remove(); });
      row.append(' ', button);
    }
    return row;
  }
  const keys = Array.isArray(value) ? value.map((_, i) => i) : Object.keys(value);
  const meta = Array.isArray(value) ? `[${keys.length}]` : `{${keys.length}}`;
  const d = h('details', {}, h('summary', {}, label !== undefined ? h('span', {class: 'k'}, String(label)) : 'database', h('span', {class: 'meta'}, meta)));
  let done = false;
  const fill = () => {
    if (done) return;
    done = true;
    const box = h('div', {class: 'tree-children'});
    for (const k of keys.slice(0, 400)) box.append(tree(value[k], k));
    if (keys.length > 400) box.append(h('div', {class: 'leaf'}, `… ${keys.length - 400} more`));
    d.append(box);
  };
  d.addEventListener('toggle', () => { if (d.open) fill(); });
  if (open) { d.open = true; fill(); }
  return d;
}

// The paths at which two database states differ, at most `limit` of them.
function diff(a, b, path, out, limit) {
  if (out.length >= limit || a === b) return;
  const oa = a !== null && typeof a === 'object', ob = b !== null && typeof b === 'object';
  if (oa && ob && Array.isArray(a) === Array.isArray(b)) {
    const keys = Array.isArray(a) ? Array.from({length: Math.max(a.length, b.length)}, (_, i) => i) : [...new Set([...Object.keys(a), ...Object.keys(b)])];
    for (const k of keys) {
      if (out.length >= limit) return;
      if (!(k in a)) out.push({path: [...path, k], kind: 'added', after: b[k]});
      else if (!(k in b)) out.push({path: [...path, k], kind: 'removed', before: a[k]});
      else diff(a[k], b[k], [...path, k], out, limit);
    }
    return;
  }
  out.push({path, kind: 'changed', before: a, after: b});
}

function typeLabel(prop) {
  if (!isObj(prop)) return '';
  if (Array.isArray(prop.anyOf)) return prop.anyOf.map(typeLabel).filter(Boolean).join(' | ');
  let label = prop.type || (prop.enum ? 'enum' : prop.properties ? 'object' : '');
  if (prop.type === 'array' && isObj(prop.items)) label = `array of ${typeLabel(prop.items) || 'any'}`;
  if (prop.format) label += ` (${prop.format})`;
  return label;
}

// A starting value for a parameter: its default, its first allowed value, or
// an empty value of its type.
function example(prop) {
  if (!isObj(prop)) return null;
  if (prop.default !== undefined && prop.default !== null) return prop.default;
  if (Array.isArray(prop.enum) && prop.enum.length) return prop.enum[0];
  switch (prop.type) {
    case 'string': return '';
    case 'integer': case 'number': return prop.minimum !== undefined ? prop.minimum : 0;
    case 'boolean': return false;
    case 'array': return [];
    case 'object': return starter(prop, false);
    default: return null;
  }
}
function starter(schema, all) {
  const out = {};
  if (!isObj(schema) || !isObj(schema.properties)) return out;
  const required = new Set(Array.isArray(schema.required) ? schema.required : []);
  for (const [name, prop] of Object.entries(schema.properties)) if (all || required.has(name)) out[name] = example(prop);
  return out;
}

function paramTable(schema) {
  const props = isObj(schema) && isObj(schema.properties) ? Object.entries(schema.properties) : [];
  if (!props.length) return h('div', {class: 'none'}, 'This tool takes no parameters.');
  const required = new Set(Array.isArray(schema.required) ? schema.required : []);
  const table = h('table', {class: 'params'});
  for (const [name, prop] of props) {
    const extra = [];
    if (isObj(prop) && Array.isArray(prop.enum)) extra.push('One of: ' + prop.enum.slice(0, 20).map((v) => JSON.stringify(v)).join(', ') + (prop.enum.length > 20 ? ', …' : ''));
    if (isObj(prop) && prop.default !== undefined && prop.default !== null) extra.push('Default: ' + JSON.stringify(prop.default));
    const limits = isObj(prop) ? ['minimum', 'maximum', 'minLength', 'maxLength', 'minItems', 'maxItems', 'pattern'].filter((k) => prop[k] !== undefined).map((k) => `${k} ${prop[k]}`) : [];
    if (limits.length) extra.push(limits.join(' · '));
    table.append(h('tr', {},
      h('td', {class: 'p-name'}, name, required.has(name) ? h('span', {class: 'req'}, 'required') : null),
      h('td', {class: 'p-type'}, typeLabel(prop) || 'any', isObj(prop) && prop.nullable ? ' | null' : ''),
      h('td', {}, isObj(prop) && prop.description ? String(prop.description) : h('span', {class: 'none'}, 'No description'), extra.map((line) => h('span', {class: 'extra'}, line)))));
  }
  return table;
}

function errorBody(data) {
  const detail = isObj(data) ? data.detail : undefined;
  if (Array.isArray(detail)) {
    return h('ul', {}, detail.map((item) => {
      const where = isObj(item) && Array.isArray(item.loc) ? item.loc.filter((part) => part !== 'body').join('.') : '';
      return h('li', {}, where ? [h('span', {class: 'mono'}, where), ': '] : null, isObj(item) && item.msg ? String(item.msg) : pretty(item));
    }));
  }
  // The validation library ends each error with a link to its own manual.
  if (typeof detail === 'string') return h('pre', {class: 'code'}, detail.split('\n').filter((line) => !/^\s*For further information visit /.test(line)).join('\n'));
  return jsonBlock(data);
}

function toolCard(toolset, tool) {
  const card = h('section', {class: 'tool'});
  const head = h('button', {class: 'tool-head', type: 'button', 'aria-expanded': 'false'},
    h('span', {class: 'chev'}, '▶'), h('span', {class: 'tool-name'}, tool.name), h('span', {class: 'tool-desc'}, firstLine(tool.description)));
  const body = h('div', {class: 'tool-body', hidden: true});
  let built = false;
  card.openTool = (open) => {
    card.classList.toggle('open', open);
    head.setAttribute('aria-expanded', open ? 'true' : 'false');
    body.hidden = !open;
    if (open && !built) { built = true; body.append(...toolBody(toolset, tool)); }
  };
  head.addEventListener('click', () => {
    const open = !card.classList.contains('open');
    card.openTool(open);
    if (open) history.replaceState(null, '', `#${toolset}/${tool.name}`);
  });
  card.dataset.tool = tool.name;
  card.append(head, body);
  return card;
}

function toolBody(toolset, tool) {
  const schema = isObj(tool.parameters) ? tool.parameters : {};
  const count = isObj(schema.properties) ? Object.keys(schema.properties).length : 0;
  const args = h('textarea', {class: 'args', spellcheck: 'false', 'aria-label': 'Arguments as JSON'});
  const fit = () => { args.style.height = 'auto'; args.style.height = Math.min(args.scrollHeight + 2, 420) + 'px'; };
  const fill = (all) => { args.value = JSON.stringify(starter(schema, all), null, 2); requestAnimationFrame(fit); };
  args.addEventListener('input', fit);
  const problem = h('div', {class: 'problem', hidden: true});
  const result = h('div', {hidden: true});
  const run = h('button', {class: 'primary', type: 'button'}, 'Run');
  const requiredOnly = h('button', {class: 'ghost small', type: 'button'}, 'Required parameters');
  const everything = h('button', {class: 'ghost small', type: 'button'}, 'All parameters');
  requiredOnly.addEventListener('click', () => fill(false));
  everything.addEventListener('click', () => fill(true));

  const call = async () => {
    problem.hidden = true;
    let payload;
    try { payload = JSON.parse(args.value.trim() || '{}'); } catch (error) { problem.textContent = `The arguments are not valid JSON: ${error.message}`; problem.hidden = false; return; }
    if (!isObj(payload)) { problem.textContent = 'The arguments must be a JSON object, for example {"query": "milk"}.'; problem.hidden = false; return; }
    run.disabled = true; run.textContent = 'Running…';
    const started = performance.now();
    let cls = 'bad', title, content;
    try {
      const response = await fetch(`/${encodeURIComponent(toolset)}/${encodeURIComponent(tool.name)}`, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)});
      const text = await response.text();
      let data; try { data = JSON.parse(text); } catch (error) { data = text; }
      if (response.ok) { cls = 'ok'; title = 'Success'; content = jsonBlock(isObj(data) && 'result' in data ? data.result : data); }
      else { title = response.status === 422 ? 'The arguments were rejected (422)' : `The tool raised an error (${response.status})`; content = errorBody(data); }
    } catch (error) { title = 'The server could not be reached'; content = h('pre', {class: 'code'}, error.message); }
    const ms = Math.round(performance.now() - started);
    const note = h('span', {class: 'sub'});
    result.className = 'result ' + cls;
    result.replaceChildren(h('div', {class: 'result-head'}, h('b', {}, title), h('span', {class: 'sub'}, `${ms} ms`), h('span', {class: 'spacer'}), note), h('div', {class: 'result-body'}, content));
    result.hidden = false;
    run.disabled = false; run.textContent = 'Run';
    const changes = await refreshDatabase(toolset, true);
    if (changes !== null) note.textContent = changes ? `Database: ${plural(changes, 'change')}` : 'Database unchanged';
  };
  run.addEventListener('click', call);
  args.addEventListener('keydown', (event) => { if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) { event.preventDefault(); call(); } });
  fill(false);
  return [
    h('div', {class: 'block'}, longText(String(tool.description || 'No description.'), 'prose')),
    h('div', {class: 'block'}, h('h3', {}, 'Parameters', count ? h('span', {class: 'n'}, String(count)) : null), paramTable(schema)),
    h('div', {class: 'block'}, h('h3', {}, 'Arguments'), args,
      h('div', {class: 'editor-bar'}, run, h('span', {class: 'keys'}, 'Ctrl+Enter'), h('span', {class: 'spacer'}), count ? [h('span', {class: 'keys'}, 'Fill with'), requiredOnly, everything] : null),
      problem, result),
  ];
}

async function fetchDatabase(toolset) {
  const response = await fetch(`/${encodeURIComponent(toolset)}/_db_state`);
  if (!response.ok) throw new Error(`The server answered ${response.status}`);
  return response.json();
}

// Fetch the database again. After a call, also record what changed. Returns
// the number of changes, or null when this toolset's database is not followed.
async function refreshDatabase(toolset, afterCall) {
  const state = databases.get(toolset);
  if (!state || !state.followed) return null;
  let value;
  try { value = await fetchDatabase(toolset); } catch (error) { state.error = error.message; paintDatabase(toolset); return null; }
  state.error = null;
  if (afterCall && state.value !== undefined) { state.changes = []; diff(state.value, value, [], state.changes, 60); }
  else if (!afterCall) state.changes = null;
  state.value = value;
  paintDatabase(toolset);
  return state.changes ? state.changes.length : 0;
}

function shortValue(value) {
  const text = JSON.stringify(value);
  return text === undefined ? '' : text.length > 240 ? text.slice(0, 240) + '…' : text;
}

function paintDatabase(toolset) {
  const state = databases.get(toolset);
  if (!state || toolset !== current) return;
  const badge = document.getElementById('db-badge');
  if (badge) { badge.hidden = !(state.changes && state.changes.length); badge.textContent = state.changes ? plural(state.changes.length, 'change') : ''; }
  const panel = document.getElementById('db-panel');
  if (!panel) return;
  panel.hidden = !state.open;
  if (!state.open) return;
  const refresh = h('button', {class: 'ghost small', type: 'button'}, 'Refresh');
  refresh.addEventListener('click', () => refreshDatabase(toolset, false));
  const head = h('div', {class: 'db-head'}, h('h3', {}, 'Database state'),
    h('span', {class: 'sub'}, state.value === undefined ? '' : `${size(JSON.stringify(state.value).length)} · updated after every call from this page`), h('span', {class: 'spacer'}), refresh);
  const parts = [head];
  if (state.error) parts.push(h('div', {class: 'problem'}, `The database could not be read: ${state.error}`));
  if (state.changes) {
    const box = h('div', {class: 'changes'}, h('div', {class: 'changes-title'}, state.changes.length ? `Changed by the last call: ${plural(state.changes.length, 'path')}${state.changes.length >= 60 ? ' or more' : ''}` : 'The last call did not change the database'));
    for (const change of state.changes) {
      const value = change.kind === 'changed' ? `${shortValue(change.before)}  →  ${shortValue(change.after)}` : shortValue(change.kind === 'added' ? change.after : change.before);
      box.append(h('div', {class: 'change'}, h('span', {class: 'kind ' + change.kind}, change.kind), h('div', {}, h('div', {class: 'path'}, change.path.join(' › ') || '(root)'), h('div', {class: 'value'}, value))));
    }
    parts.push(box);
  }
  parts.push(h('div', {class: 'db-body tree'}, state.value === undefined ? (state.error ? '' : 'Loading…') : tree(state.value, undefined, true)));
  panel.replaceChildren(...parts);
}

function toolsetView(name, openTool) {
  const info = structure[name];
  const tools = info.tools;
  const head = h('div', {class: 'view-head'}, h('h2', {class: 'mono'}, name), h('span', {class: 'sub'}, plural(tools.length, 'tool')), h('span', {class: 'spacer'}));
  const parts = [head];
  if (info.has_db) {
    const button = h('button', {class: 'ghost', type: 'button'}, 'Database state', h('span', {class: 'badge', id: 'db-badge', hidden: true}));
    button.addEventListener('click', async () => {
      const state = databases.get(name) || {};
      databases.set(name, state);
      state.open = !state.open;
      state.followed = true;
      paintDatabase(name);
      if (state.open && state.value === undefined) await refreshDatabase(name, false);
    });
    head.append(button);
    parts.push(h('div', {class: 'db', id: 'db-panel', hidden: true}));
  }
  if (!tools.length) parts.push(h('div', {class: 'empty'}, 'This toolset has no tools.'));
  let target = null;
  for (const tool of tools) {
    const card = toolCard(name, tool);
    if (tool.name === openTool) target = card;
    parts.push(card);
  }
  main.replaceChildren(...parts);
  paintDatabase(name);
  if (target) { target.openTool(true); target.scrollIntoView({block: 'start'}); }
}

function matches(tool, needle) {
  return tool.name.toLowerCase().includes(needle) || String(tool.description || '').toLowerCase().includes(needle);
}

function searchView(needle) {
  const parts = [];
  let shown = 0, total = 0;
  for (const name of Object.keys(structure).sort()) {
    const found = structure[name].tools.filter((tool) => matches(tool, needle));
    total += found.length;
    if (!found.length || shown >= MAX_MATCHES) continue;
    const pick = h('button', {class: 'ghost small', type: 'button'}, 'Open toolset');
    pick.addEventListener('click', () => { filter.value = ''; select(name); });
    parts.push(h('div', {class: 'group-title'}, h('span', {class: 'mono'}, name), ` · ${plural(found.length, 'match', 'matches')} `, pick));
    for (const tool of found.slice(0, MAX_MATCHES - shown)) parts.push(toolCard(name, tool));
    shown += Math.min(found.length, MAX_MATCHES - shown);
  }
  const head = h('div', {class: 'view-head'}, h('h2', {}, 'Tools matching “', filter.value.trim(), '”'),
    h('span', {class: 'sub'}, total > shown ? `${shown} of ${plural(total, 'match', 'matches')} shown; refine the filter to see the rest` : plural(total, 'match', 'matches')));
  current = null;
  main.replaceChildren(head, ...(parts.length ? parts : [h('div', {class: 'empty'}, 'No tool name or description contains this text.')]));
}

function paintNav() {
  const needle = filter.value.trim().toLowerCase();
  const rows = [h('div', {class: 'side-caption'}, needle ? 'Toolsets with matches' : 'Toolsets')];
  for (const name of Object.keys(structure).sort()) {
    const tools = structure[name].tools;
    const found = needle ? tools.filter((tool) => matches(tool, needle)).length : tools.length;
    if (needle && !found && !name.toLowerCase().includes(needle)) continue;
    const row = h('button', {class: 'toolset' + (name === current ? ' active' : ''), type: 'button', title: name}, h('span', {class: 'mono'}, name), h('span', {class: 'count'}, needle ? `${found} / ${tools.length}` : String(tools.length)));
    row.addEventListener('click', () => { filter.value = ''; select(name); });
    rows.push(row);
  }
  if (rows.length === 1) rows.push(h('div', {class: 'count', style: 'padding: 6px 10px'}, 'No toolset matches.'));
  nav.replaceChildren(...rows);
}

function select(name, openTool) {
  current = name;
  history.replaceState(null, '', `#${name}${openTool ? '/' + openTool : ''}`);
  paintNav();
  toolsetView(name, openTool);
  window.scrollTo(0, 0);
}

filter.addEventListener('input', () => {
  const needle = filter.value.trim().toLowerCase();
  if (needle) { searchView(needle); paintNav(); return; }
  const names = Object.keys(structure).sort();
  if (names.length) select(names[0]);
});

async function init() {
  try {
    const response = await fetch('/api/structure');
    if (!response.ok) throw new Error(`The server answered ${response.status}`);
    structure = await response.json();
  } catch (error) {
    main.replaceChildren(h('div', {class: 'failed'}, `The list of tools could not be loaded: ${error.message}`));
    return;
  }
  const names = Object.keys(structure).sort();
  const tools = names.reduce((sum, name) => sum + structure[name].tools.length, 0);
  let version = '';
  try { const info = await (await fetch('/api/info')).json(); version = info.api_version || ''; } catch (error) { /* The page works without it. */ }
  document.getElementById('context').textContent = `${version ? 'API release ' + version + ' · ' : ''}${plural(names.length, 'toolset')} · ${plural(tools, 'tool')}`;
  if (!names.length) { main.replaceChildren(h('div', {class: 'empty'}, 'No toolset is loaded. Check the --toolset option and the server log.')); return; }
  const fromHash = () => {
    const [wanted, tool] = decodeURIComponent(location.hash.slice(1)).split('/');
    select(structure[wanted] ? wanted : names[0], structure[wanted] ? tool : undefined);
  };
  // A link to a toolset or a tool also works when the page is already open.
  window.addEventListener('hashchange', () => { filter.value = ''; fromHash(); });
  fromHash();
}

const themeButton = document.getElementById('theme-toggle');
const paintTheme = () => { themeButton.textContent = document.documentElement.dataset.theme === 'light' ? 'Dark theme' : 'Light theme'; };
themeButton.addEventListener('click', () => {
  const next = document.documentElement.dataset.theme === 'light' ? 'dark' : 'light';
  document.documentElement.dataset.theme = next;
  try { localStorage.setItem('multiverse_theme', next); } catch (error) { /* The toggle also works without browser storage. */ }
  paintTheme();
});
paintTheme();
init();
"""


PLAYGROUND_HTML = """<!DOCTYPE html>
<html lang="en" data-theme="dark">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>__TITLE__</title>
<link rel="icon" type="image/png" sizes="32x32" href="/playground/favicon-32.png?v=5">
<link rel="icon" type="image/svg+xml" sizes="any" href="/playground/favicon.svg?v=5">
<link rel="icon" type="image/x-icon" sizes="16x16 32x32 48x48" href="/playground/favicon.ico?v=5">
<link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png?v=4">
<script>try { if (localStorage.getItem('multiverse_theme') === 'light') document.documentElement.dataset.theme = 'light'; } catch (e) {}</script>
<style>__STYLE__</style>
</head>
<body>
<header class="top">
  <div class="brand">
    <img class="brand-mark" src="/playground/favicon.svg?v=5" width="38" height="38" alt="" onerror="this.remove()">
    <div><div class="brand-name">MultiVerse</div><h1>API playground</h1></div>
  </div>
  <div class="context">
    <span class="context-label">Simulated services</span>
    <span class="context-value" id="context">Loading…</span>
  </div>
  <a class="ghost" href="/docs">API reference</a>
  <button class="ghost" type="button" id="theme-toggle">Light theme</button>
</header>
<div class="layout">
  <aside class="side">
    <input type="search" id="filter" placeholder="Filter tools" aria-label="Filter tools by name or description">
    <nav id="toolsets"></nav>
  </aside>
  <main id="main"><div class="empty">Loading the tools…</div></main>
</div>
<script>__SCRIPT__</script>
</body>
</html>
"""


@app.get("/", include_in_schema=False)
def get_root():
  return RedirectResponse(url="/playground")


@app.get("/playground", response_class=HTMLResponse, include_in_schema=False)
def get_custom_playground():
  html_content = (
      PLAYGROUND_HTML.replace("__TITLE__", PLAYGROUND_TITLE)
      .replace("__STYLE__", PLAYGROUND_STYLE)
      .replace("__SCRIPT__", PLAYGROUND_SCRIPT)
  )
  return HTMLResponse(content=html_content)


@app.get("/apple-touch-icon.png", include_in_schema=False)
def get_apple_touch_icon():
  return FileResponse(
      os.path.join(STATIC_DIR, "apple-touch-icon.png"), media_type="image/png"
  )


@app.get("/playground/{name}", include_in_schema=False)
def get_playground_favicon(name: str):
  media_type = FAVICONS.get(name)
  path = os.path.join(STATIC_DIR, name)
  if media_type is None or not os.path.isfile(path):
    raise HTTPException(status_code=404, detail="Not Found")
  return FileResponse(path, media_type=media_type)


# Path to APIs. In Docker this is /content/APIs. Local fallback.
API_ROOT = os.path.join(os.getcwd(), "APIs")
if os.path.exists("/content/APIs"):
  API_ROOT = "/content/APIs"

sys.path.append(os.path.dirname(API_ROOT))
sys.path.append(API_ROOT)


def discover_and_register_tools(allowed_toolsets: Optional[List[str]] = None):
  logger.info(f"Scanning for APIs in {API_ROOT}...")
  if allowed_toolsets:
    logger.info(f"Filtering for toolsets: {allowed_toolsets}")

  # We want to find subdirectories in API_ROOT that are packages
  # e.g., notes_and_lists, salespower

  if not os.path.exists(API_ROOT):
    logger.error(f"API directory not found: {API_ROOT}")
    return

  # Build the list of candidate packages (dirs with __init__.py), optionally
  # filtered. Tool discovery itself is delegated to the canonical
  # discover_tools_from_code (shared with serve_harness) so both servers serve
  # exactly the _function_map-derived tool set the schema generator produces —
  # no per-server submodule-walking or spec['name'] heuristics that can drift.
  modules = []
  for item in sorted(os.listdir(API_ROOT)):
    if allowed_toolsets is not None and item not in allowed_toolsets:
      continue
    item_path = os.path.join(API_ROOT, item)
    if os.path.isdir(item_path) and os.path.exists(
        os.path.join(item_path, "__init__.py")
    ):
      modules.append(item)

  discovered = discover_tools_from_code(API_ROOT, modules)
  for toolset, tools in discovered.items():
    if toolset not in API_STRUCTURE:
      API_STRUCTURE[toolset] = {"tools": [], "has_db": False}
    for tool_name, info in tools.items():
      register_tool_endpoint(toolset, tool_name, info["func"], info["spec"])
    logger.info(f"Registered {len(tools)} tools in {toolset}")

  # DB-state endpoints are independent of tool discovery — register one per
  # package that ships a SimulationEngine.db (including those, like common_utils,
  # that expose no tools).
  for toolset in modules:
    try:
      db_module = importlib.import_module(f"{toolset}.SimulationEngine.db")
    except (ImportError, AttributeError):
      continue  # not all APIs have a SimulationEngine.db
    if hasattr(db_module, "DB"):
      register_db_state_endpoint(toolset, db_module.DB)
      if toolset not in API_STRUCTURE:
        API_STRUCTURE[toolset] = {"tools": [], "has_db": False}
      API_STRUCTURE[toolset]["has_db"] = True


def register_db_state_endpoint(toolset: str, db_obj: Any):
  logger.info(f"Registering DB state viewer for: {toolset}")

  @app.get(
      f"/{toolset}/_db_state",
      tags=[toolset],
      summary=f"View initial/current state of {toolset} database",
      description=(
          f"Returns the full JSON content of the mock database for {toolset}."
      ),
  )
  async def get_db_state():
    return db_obj


def register_tool_endpoint(
    toolset: str, tool_name: str, func: callable, spec: Optional[Dict] = None
):
  # `spec` is the served FD (description/parameters the playground shows). It
  # comes from discover_tools_from_code (the committed Schemas/<mod>.json, same
  # as the agents see). Falls back to the function's own @tool_spec when called
  # without one (e.g. unit tests).
  if spec is None:
    spec = func.spec
  logger.info(f"Registering tool: {toolset}/{tool_name}")

  description = spec.get("description", func.__doc__)
  parameters_schema = spec.get("parameters", {})

  # Generate default input for Playground
  default_input = generate_json_example(parameters_schema)

  # Add to structure. `parameters` is the schema the page documents and
  # builds its starting arguments from.
  if toolset in API_STRUCTURE:
    API_STRUCTURE[toolset]["tools"].append({
        "name": tool_name,
        "description": description,
        "default_input": default_input,
        "parameters": parameters_schema,
    })

  # Generate Pydantic model for input
  InputModel = json_schema_to_pydantic(f"{tool_name}_Input", parameters_schema)

  @app.post(
      f"/{toolset}/{tool_name}",
      tags=[toolset],
      summary=description.split("\n")[0] if description else tool_name,
      description=description,
  )
  async def wrapper(params: InputModel = Body(...)):
    try:
      kwargs = params_to_kwargs(params)

      result = func(**kwargs)
      return {"status": "success", "result": result}
    except Exception as e:
      raise HTTPException(status_code=500, detail=str(e))


@app.get("/health")
def health_check():
  return {"status": "ok"}


if __name__ == "__main__":
  import argparse

  import uvicorn

  parser = argparse.ArgumentParser(description="MultiVerse API Playground")
  parser.add_argument(
      "--toolset",
      help=(
          "Specific toolsets to load (comma separated, e.g."
          " 'gridwell_mail,notes_and_lists')"
      ),
  )
  parser.add_argument("--api-version", type=normalize_api_version, default=None)
  parser.add_argument(
      "--host",
      default="0.0.0.0",
      help=(
          "Address to listen on. The default serves the container's published"
          " port; use 127.0.0.1 when running outside a container."
      ),
  )
  parser.add_argument(
      "--port", type=int, default=8000, help="Port to listen on."
  )
  args = parser.parse_args()
  os.environ["MULTIVERSE_API_VERSION"] = get_api_version(args.api_version)
  if args.port != 8000:
    os.environ.setdefault(PUBLIC_PORT_ENV, str(args.port))
  if (
      "MULTIVERSE_IMAGE_API_VERSION" in os.environ
      or "MULTIVERSE_API_CONTENT_TAR" in os.environ
  ):
    validate_image_api_identity(args.api_version, image_environment=os.environ)
  if os.path.isdir("/content/APIs"):
    API_ROOT = "/content/APIs"
  else:
    from multiverse_cli.runtime import resolve_api_source_root

    API_ROOT = resolve_api_source_root(args.api_version)
  sys.path.append(os.path.dirname(API_ROOT))
  sys.path.append(API_ROOT)

  allowed_toolsets = None
  if args.toolset:
    allowed_toolsets = [d.strip() for d in args.toolset.split(",")]

  # Start discovery with filters
  discover_and_register_tools(allowed_toolsets=allowed_toolsets)

  uvicorn.run(app, host=args.host, port=args.port)
