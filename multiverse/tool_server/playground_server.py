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
from fastapi.responses import HTMLResponse
from multiverse_cli.release import get_api_version
from multiverse_cli.release import normalize_api_version
from multiverse_cli.release import validate_image_api_identity

from multiverse.tool_server.serving import discover_tools_from_code
from multiverse.tool_server.serving import json_schema_to_pydantic
from multiverse.tool_server.serving import params_to_kwargs

# Setup logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("api_server")


@asynccontextmanager
async def lifespan(app: FastAPI):
  # Startup: Print banner
  print("\n" + "=" * 60, flush=True)
  print("MULTIVERSE PLAYGROUND IS READY", flush=True)
  print("Interactive Docs:  http://localhost:8000/docs", flush=True)
  print("Custom Playground: http://localhost:8000/playground", flush=True)
  print("=" * 60 + "\n", flush=True)
  yield


app = FastAPI(
    title="MultiVerse API Playground",
    description="Interactive documentation for MultiVerse mock APIs.",
    lifespan=lifespan,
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


@app.get("/playground", response_class=HTMLResponse, include_in_schema=False)
def get_custom_playground():
  html_content = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>MultiVerse Playground</title>
    <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.9.0/styles/github-dark.min.css">
    <script src="https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.9.0/highlight.min.js"></script>
    <style>
        body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif; background-color: #0d1117; color: #c9d1d9; margin: 0; padding: 20px; }
        .container { max-width: 1200px; margin: 0 auto; }
        h1 { color: #fff; border-bottom: 1px solid #30363d; padding-bottom: 10px; }

        /* toolset Section */
        .toolset-section { background: #161b22; border: 1px solid #30363d; border-radius: 6px; margin-bottom: 30px; overflow: hidden; }
        .toolset-header { padding: 15px 20px; background: #21262d; border-bottom: 1px solid #30363d; display: flex; justify-content: space-between; align-items: center; }
        .toolset-title { font-size: 1.2em; font-weight: 600; color: #58a6ff; }

        /* DB State */
        .db-state-container { padding: 0; background: #0d1117; border-bottom: 1px solid #30363d; display: none; }
        .db-state-container.active { display: block; }
        .db-state-box pre { margin: 0; padding: 15px; overflow-x: auto; max-height: 600px; overflow-y: auto; font-size: 13px; }
        .changed-flash { animation: flash-green 1s ease-out; }
        @keyframes flash-green { 0% { background-color: rgba(46, 160, 67, 0.4); } 100% { background-color: #0d1117; } }

        /* Tool List */
        .tool-list { padding: 10px; display: flex; flex-direction: column; gap: 8px; }

        /* Expandable Tool Card */
        .tool-card { background: #0d1117; border: 1px solid #30363d; border-radius: 6px; overflow: hidden; }
        .tool-header {
            padding: 12px 15px;
            cursor: pointer;
            display: flex;
            align-items: center;
            justify-content: space-between;
            user-select: none;
            transition: background 0.2s;
        }
        .tool-header:hover { background: #161b22; }
        .tool-card.active .tool-header { background: #1f242c; border-bottom: 1px solid #30363d; }

        .tool-info { display: flex; align-items: baseline; gap: 15px; overflow: hidden; }
        .tool-name { font-weight: 600; color: #79c0ff; font-family: monospace; font-size: 1.1em; }
        .tool-desc { font-size: 0.9em; color: #8b949e; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 600px; }
        .arrow { color: #8b949e; font-size: 0.8em; transition: transform 0.2s; }
        .tool-card.active .arrow { transform: rotate(180deg); }

        .tool-body { display: none; padding: 15px; background: #0d1117; }
        .tool-card.active .tool-body { display: block; }

        /* Textarea Auto-expand */
        .tool-args {
            width: 100%;
            background: #161b22;
            border: 1px solid #30363d;
            border-radius: 4px;
            color: #c9d1d9;
            font-family: ui-monospace, SFMono-Regular, SF Mono, Menlo, Consolas, Liberation Mono, monospace;
            font-size: 13px;
            padding: 10px;
            box-sizing: border-box;
            resize: none;
            margin-bottom: 10px;
            overflow: hidden;
            min-height: 60px;
        }
        .tool-args:focus { border-color: #58a6ff; outline: none; }

        .run-btn { background: #238636; color: #fff; border: 1px solid rgba(240,246,252,0.1); padding: 8px 16px; border-radius: 6px; cursor: pointer; font-size: 0.9em; font-weight: 600; }
        .run-btn:hover { background: #2ea043; }

        .result-box { margin-top: 15px; padding: 10px; border-radius: 4px; font-family: monospace; font-size: 13px; white-space: pre-wrap; display: none; }
        .result-box.error { background: rgba(248,81,73,0.1); border: 1px solid rgba(248,81,73,0.4); color: #ff7b72; }
        .result-box.success { background: rgba(46,160,67,0.1); border: 1px solid rgba(46,160,67,0.4); color: #7ee787; }

        .toggle-db-btn { font-size: 0.8em; background: #21262d; padding: 5px 10px; border-radius: 4px; border: 1px solid #30363d; color: #c9d1d9; cursor: pointer; }
        .toggle-db-btn:hover { background: #30363d; }
    </style>
</head>
<body>
    <div class="container">
        <h1>MultiVerse Playground</h1>
        <div id="app">Loading...</div>
    </div>

    <script>
        const app = document.getElementById('app');
        let apiStructure = {};

        async function init() {
            try {
                const res = await fetch('/api/structure');
                apiStructure = await res.json();
                render();
            } catch (e) {
                app.innerHTML = `<div style="color:red">Error loading API structure: ${e.message}</div>`;
            }
        }

        async function fetchDB(toolset) {
            try {
                const res = await fetch(`/${toolset}/_db_state`);
                if (res.ok) {
                    return await res.json();
                }
            } catch (e) { console.error(e); }
            return null;
        }

        function autoResize(el) {
            el.style.height = 'auto';
            el.style.height = el.scrollHeight + 'px';
        }

        function toggleTool(header) {
            const card = header.closest('.tool-card');
            card.classList.toggle('active');
            if (card.classList.contains('active')) {
                const ta = card.querySelector('.tool-args');
                autoResize(ta);
            }
        }

        async function runTool(toolset, tool, btn) {
            const card = btn.closest('.tool-card');
            const input = card.querySelector('.tool-args').value;
            const resultBox = card.querySelector('.result-box');
            let body;

            try {
                body = JSON.parse(input);
            } catch (e) {
                alert("Invalid JSON");
                return;
            }

            btn.disabled = true;
            btn.innerText = "Running...";
            resultBox.style.display = 'none';

            try {
                const res = await fetch(`/${toolset}/${tool}`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(body)
                });
                const data = await res.json();

                resultBox.style.display = 'block';
                if (res.ok) {
                    resultBox.className = 'result-box success';
                    resultBox.innerText = JSON.stringify(data.result, null, 2);
                } else {
                    resultBox.className = 'result-box error';
                    resultBox.innerText = JSON.stringify(data, null, 2);
                }

                // Refresh DB State
                if (apiStructure[toolset].has_db) {
                    await updateDBState(toolset);
                }

            } catch (e) {
                resultBox.style.display = 'block';
                resultBox.className = 'result-box error';
                resultBox.innerText = "Network Error: " + e.message;
            } finally {
                btn.disabled = false;
                btn.innerText = "Run";
            }
        }

        async function updateDBState(toolset) {
            const dbContainer = document.getElementById(`db-container-${toolset}`);
            const codeBlock = dbContainer.querySelector('code');
            const oldStateStr = codeBlock.textContent; // compare raw text

            const newState = await fetchDB(toolset);
            if (!newState) return;

            // CLIENT-SIDE BEAUTIFICATION: 2-space indent
            const newStateStr = JSON.stringify(newState, null, 2);

            if (newStateStr !== oldStateStr) {
                codeBlock.textContent = newStateStr;
                delete codeBlock.dataset.highlighted; // Reset highlight.js cache
                hljs.highlightElement(codeBlock);

                // Visual Flash
                const flashBox = dbContainer.querySelector('.db-state-box');
                flashBox.classList.remove('changed-flash');
                void flashBox.offsetWidth;
                flashBox.classList.add('changed-flash');
            }
        }

        function toggleDB(toolset) {
            const container = document.getElementById(`db-container-${toolset}`);
            container.classList.toggle('active');
            if (container.classList.contains('active')) {
                // Fetch if mostly empty (Loading...)
                if (container.querySelector('code').innerText === "Loading...") {
                    updateDBState(toolset);
                }
            }
        }

        function render() {
            app.innerHTML = '';
            for (const [toolset, info] of Object.entries(apiStructure)) {
                const section = document.createElement('div');
                section.className = 'toolset-section';

                let dbHtml = '';
                let dbBtn = '';
                if (info.has_db) {
                    dbBtn = `<button class="toggle-db-btn" onclick="toggleDB('${toolset}')">View Database State</button>`;
                    dbHtml = `
                        <div id="db-container-${toolset}" class="db-state-container">
                            <div class="db-state-box">
                                <pre><code class="language-json">Loading...</code></pre>
                            </div>
                        </div>`;
                }

                let toolsHtml = info.tools.map(tool => `
                    <div class="tool-card">
                        <div class="tool-header" onclick="toggleTool(this)">
                            <div class="tool-info">
                                <span class="tool-name">${tool.name}</span>
                                <span class="tool-desc">${tool.description ? tool.description.split('\\n')[0] : ''}</span>
                            </div>
                            <div class="arrow">▼</div>
                        </div>
                        <div class="tool-body">
                            <div style="margin-bottom:5px; color:#8b949e; font-size:0.85em;">Arguments (JSON):</div>
                            <textarea class="tool-args" oninput="autoResize(this)">${JSON.stringify(tool.default_input, null, 2)}</textarea>
                            <button class="run-btn" onclick="runTool('${toolset}', '${tool.name}', this)">Run</button>
                            <div class="result-box"></div>
                        </div>
                    </div>
                `).join('');

                section.innerHTML = `
                    <div class="toolset-header">
                        <div class="toolset-title">${toolset}</div>
                        ${dbBtn}
                    </div>
                    ${dbHtml}
                    <div class="tool-list">
                        ${toolsHtml}
                    </div>
                `;
                app.appendChild(section);

                // Initial DB Fetch if active by default? No, let user toggle it.
                // But we can pre-fetch if we wanted.
            }
        }

        init();
    </script>
</body>
</html>
    """
  return HTMLResponse(content=html_content)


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

  # Add to structure
  if toolset in API_STRUCTURE:
    API_STRUCTURE[toolset]["tools"].append({
        "name": tool_name,
        "description": description,
        "default_input": default_input,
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
  args = parser.parse_args()
  os.environ["MULTIVERSE_API_VERSION"] = get_api_version(args.api_version)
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

  uvicorn.run(app, host="0.0.0.0", port=8000)
