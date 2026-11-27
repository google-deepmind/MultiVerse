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
Simple web UI for viewing and filtering dataset samples.

Usage (standalone):
    python cli/sample_viewer.py --input hf://datasets/google/MultiVerse@v1.1.0/data/ST

Usage (via multiverse CLI):
    multiverse samples --input hf://datasets/google/MultiVerse@v1.1.0/data/ST
    multiverse samples --input /path/to/data/ST --port 7082
"""

import argparse
import html
import json
import os
import sys

from flask import Flask
from flask import render_template_string
from flask import request

# PROJECT_ROOT is parent of cli/ directory
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
  sys.path.insert(0, PROJECT_ROOT)

from multiverse.schema.task_schema import normalize_task

app = Flask(__name__)
TASKS = []


HTML_TEMPLATE = """
<!DOCTYPE html>
<html>
<head>
    <title>MultiVerse Sample Viewer</title>
    <style>
        * { box-sizing: border-box; }
        body { 
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, monospace;
            margin: 0; padding: 20px; background: #1e1e1e; color: #d4d4d4;
        }
        h1 { color: #569cd6; margin-bottom: 10px; }
        .stats { color: #6a9955; margin-bottom: 20px; }
        .filters { 
            background: #252526; padding: 15px; border-radius: 5px; 
            margin-bottom: 20px; display: flex; flex-wrap: wrap; gap: 15px; align-items: center;
        }
        .filter-group { display: flex; align-items: center; gap: 5px; }
        .filter-group label { color: #9cdcfe; }
        select, input[type="text"] { 
            background: #3c3c3c; color: #d4d4d4; border: 1px solid #555; 
            padding: 5px 10px; border-radius: 3px;
        }
        input[type="text"] { width: 200px; }
        button { 
            background: #0e639c; color: white; border: none; 
            padding: 8px 16px; border-radius: 3px; cursor: pointer;
        }
        button:hover { background: #1177bb; }
        .sample { 
            background: #252526; margin-bottom: 10px; border-radius: 5px; 
            border-left: 3px solid #569cd6;
        }
        .sample-header { 
            padding: 10px 15px; cursor: pointer; display: flex; 
            justify-content: space-between; align-items: center;
        }
        .sample-header:hover { background: #2d2d2d; }
        .sample-id { color: #dcdcaa; font-weight: bold; }
        .sample-tags { display: flex; gap: 8px; }
        .tag { 
            padding: 2px 8px; border-radius: 3px; font-size: 12px; 
        }
        .tag-mt { background: #4ec9b0; color: #1e1e1e; }
        .tag-st { background: #569cd6; color: #1e1e1e; }
        .tag-golden { background: #6a9955; color: #1e1e1e; }
        .tag-instruction { background: #c586c0; color: #1e1e1e; }
        .tag-tool { background: #ce9178; color: #1e1e1e; font-size: 10px; display: inline-flex; align-items: center; }
        .sample-content { 
            display: none; padding: 15px; border-top: 1px solid #3c3c3c;
            max-height: 600px; overflow: auto;
        }
        .sample.expanded .sample-content { display: block; }
        .json-key { color: #9cdcfe; }
        .json-string { color: #ce9178; }
        .json-number { color: #b5cea8; }
        .json-boolean { color: #569cd6; }
        .json-null { color: #569cd6; }
        .json-bracket { color: #d4d4d4; }
        pre { margin: 0; white-space: pre-wrap; word-wrap: break-word; font-size: 13px; }
        .collapsible { cursor: pointer; }
        .collapsible::before { content: '▼ '; color: #569cd6; }
        .collapsible.collapsed::before { content: '▶ '; }
        .collapsible.collapsed + .nested { display: none; }
        .nested { margin-left: 20px; }
        .pagination { margin-top: 20px; display: flex; gap: 10px; align-items: center; }
        .pagination a { color: #569cd6; text-decoration: none; padding: 5px 10px; }
        .pagination a:hover { background: #3c3c3c; border-radius: 3px; }
        .pagination .current { background: #0e639c; color: white; padding: 5px 10px; border-radius: 3px; }
        .highlight { background: #613214; }
        /* Tool chip selector */
        .tool-chips { display: flex; flex-wrap: wrap; gap: 6px; max-width: 400px; }
        .tool-chip { 
            padding: 3px 10px; border-radius: 12px; font-size: 11px; cursor: pointer;
            background: #3c3c3c; color: #d4d4d4; border: 1px solid #555;
            transition: all 0.15s ease;
        }
        .tool-chip:hover { background: #4c4c4c; border-color: #777; }
        .tool-chip.selected { background: #ce9178; color: #1e1e1e; border-color: #ce9178; }
        .tool-chip input { display: none; }
    </style>
</head>
<body>
    <h1>MultiVerse Sample Viewer</h1>
    <div class="stats">
        Total: {{ total }} samples | Showing: {{ showing }} | Page {{ page }} of {{ total_pages }}
    </div>
    
    <form class="filters" method="GET">
        <div class="filter-group">
            <label>Turn Type:</label>
            <select name="turn_type">
                <option value="">All</option>
                <option value="st" {{ 'selected' if filters.turn_type == 'st' else '' }}>Single-Turn</option>
                <option value="mt" {{ 'selected' if filters.turn_type == 'mt' else '' }}>Multi-Turn</option>
            </select>
        </div>
        <div class="filter-group">
            <label>Golden Answer:</label>
            <select name="golden">
                <option value="">All</option>
                <option value="yes" {{ 'selected' if filters.golden == 'yes' else '' }}>Yes</option>
                <option value="no" {{ 'selected' if filters.golden == 'no' else '' }}>No</option>
            </select>
        </div>
        <div class="filter-group">
            <label>Instruction:</label>
            <select name="instruction">
                <option value="">All</option>
                <option value="yes" {{ 'selected' if filters.instruction == 'yes' else '' }}>Yes</option>
                <option value="no" {{ 'selected' if filters.instruction == 'no' else '' }}>No</option>
            </select>
        </div>
        <div class="filter-group" style="flex-direction: column; align-items: flex-start;">
            <label>Tools (click to toggle):</label>
            <div class="tool-chips">
                {% for tool in all_tools %}
                <label class="tool-chip {{ 'selected' if tool in filters.tools else '' }}">
                    <input type="checkbox" name="tools" value="{{ tool }}" {{ 'checked' if tool in filters.tools else '' }}
                           onchange="this.parentElement.classList.toggle('selected', this.checked)">
                    {{ tool }}
                </label>
                {% endfor %}
            </div>
        </div>
        <div class="filter-group">
            <label>Search:</label>
            <input type="text" name="search" value="{{ filters.search }}" placeholder="Search in JSON...">
        </div>
        <button type="submit">Filter</button>
        <a href="/" style="color: #569cd6;">Reset</a>
    </form>
    
    <div class="samples">
        {% for sample in samples %}
        <div class="sample" id="sample-{{ loop.index }}">
            <div class="sample-header" onclick="toggleSample(this)">
                <span class="sample-id">{{ sample.task_id or 'Unknown ID' }}</span>
                <div class="sample-tags">
                    {% if sample.is_mt %}
                    <span class="tag tag-mt">MT</span>
                    {% else %}
                    <span class="tag tag-st">ST</span>
                    {% endif %}
                    {% if sample.has_golden %}
                    <span class="tag tag-golden">Golden</span>
                    {% endif %}
                    {% if sample.has_instruction %}
                    <span class="tag tag-instruction">Instruction</span>
                    {% endif %}
                    {% for tool in sample.tools %}
                    <span class="tag tag-tool">{{ tool }}</span>
                    {% endfor %}
                </div>
            </div>
            <div class="sample-content">
                <pre>{{ sample.json_html | safe }}</pre>
            </div>
        </div>
        {% endfor %}
    </div>
    
    {% if total_pages > 1 %}
    <div class="pagination">
        {% if page > 1 %}
        <a href="?{{ query_string }}&page={{ page - 1 }}">&laquo; Prev</a>
        {% endif %}
        
        {% for p in range(1, total_pages + 1) %}
            {% if p == page %}
            <span class="current">{{ p }}</span>
            {% elif p <= 3 or p > total_pages - 3 or (p >= page - 2 and p <= page + 2) %}
            <a href="?{{ query_string }}&page={{ p }}">{{ p }}</a>
            {% elif p == 4 or p == total_pages - 3 %}
            <span>...</span>
            {% endif %}
        {% endfor %}
        
        {% if page < total_pages %}
        <a href="?{{ query_string }}&page={{ page + 1 }}">Next &raquo;</a>
        {% endif %}
    </div>
    {% endif %}
    
    <script>
        function toggleSample(header) {
            header.parentElement.classList.toggle('expanded');
        }
        
        document.querySelectorAll('.collapsible').forEach(el => {
            el.addEventListener('click', function(e) {
                e.stopPropagation();
                this.classList.toggle('collapsed');
            });
        });
    </script>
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


def is_multiturn(task: dict) -> bool:
  """Check if a task is multi-turn: it has user goals."""
  user_sim = task.get("user_simulation_metadata", {})
  return bool(user_sim.get("user_goals", []))


def has_golden_answer(task: dict) -> bool:
  return bool(task.get("gold_trajectories"))


def has_instruction(task: dict) -> bool:
  env_config = task.get("environment_config", {})
  dev_instr = env_config.get("developer_instruction", {})
  instr_text = dev_instr.get("instruction_text", "")
  return bool(instr_text and instr_text.strip())


def get_tools_needed(task: dict) -> list:
  """Extract the connector names of the task's available services."""
  task = normalize_task(task)
  env_config = task.get("environment_config", {})
  tools_needed = env_config.get("available_services", [])
  return [
      tool.get("connector", "")
      for tool in tools_needed
      if tool.get("connector")
  ]


def format_json_html(obj, indent=0, search_term=""):
  """Format JSON with syntax highlighting and collapsible sections."""

  def highlight_if_match(text, search_term):
    if search_term and search_term.lower() in text.lower():
      return f'<span class="highlight">{html.escape(text)}</span>'
    return html.escape(text)

  if isinstance(obj, dict):
    if not obj:
      return '<span class="json-bracket">{}</span>'

    items = []
    for key, value in obj.items():
      key_html = (
          "<span"
          f' class="json-key">"{highlight_if_match(key, search_term)}"</span>'
      )
      value_html = format_json_html(value, indent + 1, search_term)
      items.append(f"{key_html}: {value_html}")

    if len(obj) > 1 or any(isinstance(v, (dict, list)) for v in obj.values()):
      inner = ",\n".join("  " * (indent + 1) + item for item in items)
      return (
          '<span class="collapsible json-bracket">{</span><div'
          f' class="nested">\n{inner}\n{"  " * indent}</div><span'
          ' class="json-bracket">}</span>'
      )
    else:
      inner = ", ".join(items)
      return (
          f'<span class="json-bracket">{{</span> {inner} <span'
          ' class="json-bracket">}</span>'
      )

  elif isinstance(obj, list):
    if not obj:
      return '<span class="json-bracket">[]</span>'

    items = [format_json_html(item, indent + 1, search_term) for item in obj]

    if len(obj) > 1 or any(isinstance(v, (dict, list)) for v in obj):
      inner = ",\n".join("  " * (indent + 1) + item for item in items)
      return (
          '<span class="collapsible json-bracket">[</span><div'
          f' class="nested">\n{inner}\n{"  " * indent}</div><span'
          ' class="json-bracket">]</span>'
      )
    else:
      inner = ", ".join(items)
      return (
          f'<span class="json-bracket">[</span> {inner} <span'
          ' class="json-bracket">]</span>'
      )

  elif isinstance(obj, str):
    return (
        "<span"
        f' class="json-string">"{highlight_if_match(obj, search_term)}"</span>'
    )
  elif isinstance(obj, bool):
    return f'<span class="json-boolean">{str(obj).lower()}</span>'
  elif isinstance(obj, (int, float)):
    return f'<span class="json-number">{obj}</span>'
  elif obj is None:
    return '<span class="json-null">null</span>'
  else:
    return html.escape(str(obj))


@app.route("/")
def index():
  # Get filter parameters
  turn_type = request.args.get("turn_type", "")
  golden = request.args.get("golden", "")
  instruction = request.args.get("instruction", "")
  tools_filter = request.args.getlist("tools")  # Multi-select returns list
  search = request.args.get("search", "")
  page = int(request.args.get("page", 1))
  per_page = 20

  filters = {
      "turn_type": turn_type,
      "golden": golden,
      "instruction": instruction,
      "tools": tools_filter,
      "search": search,
  }

  # Collect all unique tools across all tasks for the dropdown
  all_tools = set()
  for task in TASKS:
    all_tools.update(get_tools_needed(task))
  all_tools = sorted(all_tools)

  # Filter tasks
  filtered_tasks = []
  for task in TASKS:
    is_mt = is_multiturn(task)
    has_gold = has_golden_answer(task)
    has_instr = has_instruction(task)
    tools = get_tools_needed(task)
    task_str = json.dumps(task)

    # Apply filters
    if turn_type == "mt" and not is_mt:
      continue
    if turn_type == "st" and is_mt:
      continue
    if golden == "yes" and not has_gold:
      continue
    if golden == "no" and has_gold:
      continue
    if instruction == "yes" and not has_instr:
      continue
    if instruction == "no" and has_instr:
      continue
    if tools_filter and not all(t in tools for t in tools_filter):
      continue
    if search and search.lower() not in task_str.lower():
      continue

    filtered_tasks.append({
        "task": task,
        "task_id": normalize_task(task).get("task_id", "Unknown"),
        "is_mt": is_mt,
        "has_golden": has_gold,
        "has_instruction": has_instr,
        "tools": tools,
    })

  # Pagination
  total = len(filtered_tasks)
  total_pages = max(1, (total + per_page - 1) // per_page)
  page = max(1, min(page, total_pages))
  start = (page - 1) * per_page
  end = start + per_page
  page_tasks = filtered_tasks[start:end]

  # Format JSON for display
  for item in page_tasks:
    item["json_html"] = format_json_html(item["task"], search_term=search)

  # Build query string without page
  query_parts = []
  for key, value in filters.items():
    if value:
      if isinstance(value, list):
        for v in value:
          query_parts.append(f"{key}={v}")
      else:
        query_parts.append(f"{key}={value}")
  query_string = "&".join(query_parts)

  return render_template_string(
      HTML_TEMPLATE,
      samples=page_tasks,
      total=len(TASKS),
      showing=total,
      page=page,
      total_pages=total_pages,
      filters=filters,
      query_string=query_string,
      all_tools=all_tools,
  )


def run_server(
    host: str = "127.0.0.1",
    port: int = 5000,
    dataset: str | None = None,
):
  """Run the sample viewer for an explicit dataset reference."""
  global TASKS

  print(f"Loading {dataset}...")
  TASKS = load_tasks(dataset=dataset)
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
