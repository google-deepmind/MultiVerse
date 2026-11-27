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

"""Environment setup for the visualizer.

Loads a task, extracts its modules and database setup code, runs the setup,
discovers the API modules and snapshots database state (load_sample,
extract_modules, extract_db_init_code, run_db_init, setup_api_sys_path,
discover_all_modules, init_sample, snapshot_db_state). It runs without a tool
server and logs through the standard library.
"""

import ast
import importlib
import json
import logging
import os
import subprocess
import sys
from typing import Any
from typing import Dict
from typing import List
from typing import Tuple

from multiverse.utils.db_init_filter import classify_db_init_shell_command

from ..task_schema import normalize_task
from .tool_serving import discover_tools_from_code
from .tool_serving import gold_used_connectors

logger = logging.getLogger(__name__)


# --- Sample loading ---


def load_sample(sample_path: str) -> dict:
  """Load a sample JSON file."""
  with open(sample_path, "r") as f:
    return normalize_task(json.load(f))


def extract_modules(sample: dict) -> List[str]:
  """Extract the service names of a task."""
  sample = normalize_task(sample)
  env_config = sample.get("environment_config", {})
  tools = env_config.get("available_services", [])
  modules = [t["connector"].lower() for t in tools if t.get("connector")]
  if os.environ.get("ONLY_GOLD_SERVICES") == "1":
    trimmed = gold_used_connectors(modules, sample.get("gold_trajectories"))
    if trimmed != modules:
      logger.info(
          "[ONLY_GOLD_SERVICES] modules trimmed %s -> %s", modules, trimmed
      )
    modules = trimmed
  return modules


def extract_db_init_code(sample: dict) -> str:
  """Assemble the db_init code from the task's initialization fields."""
  sample = normalize_task(sample)
  env_config = sample.get("environment_config", {})
  init = env_config.get("initialization", {})

  init_code = init.get("setup_code", "") or ""
  install = init.get("install_dependencies_and_clone_repos_code")

  if install:
    db_init = (install or "") + "\nimport os\n" + (init_code or "")
  else:
    db_init = "import os\n" + init_code

  if "import json" not in db_init and (
      "json.loads" in db_init or "json.load" in db_init
  ):
    db_init = "import json\n" + db_init

  return db_init


# --- DB initialization ---


class _RuntimePaths(ast.NodeTransformer):
  """Resolve notebook runtime paths without rewriting embedded JSON fixtures."""

  def __init__(self, api_root: str):
    self.content_dir = os.path.dirname(os.path.abspath(api_root))

  def visit_Constant(self, node):
    value = node.value
    if isinstance(value, str):
      for directory in ("APIs", "DBs", "Schemas", "WS_DATA", "workspace"):
        prefix = f"/content/{directory}"
        if value == prefix or value.startswith(prefix + "/"):
          replacement = (
              os.path.join(self.content_dir, directory) + value[len(prefix) :]
          )
          return ast.copy_location(ast.Constant(value=replacement), node)
    return node


def run_db_init(db_init: str, api_root: str):
  """Execute db_init code, matching notebook_utils.execute_db_init."""
  logger.info("Running DB initialization code...")

  lines = db_init.splitlines()

  for ln in lines:
    ln_stripped = ln.strip()
    if ln_stripped.startswith("!"):
      command = ln_stripped[1:].strip()
      classification = classify_db_init_shell_command(command)
      if classification in {"skip_bundled", "skip_uv_bootstrap"}:
        logger.info("Skipping installed runtime dependencies: %s", command)
      elif classification == "forbidden_install":
        raise RuntimeError(
            "db_init attempted to install packages into the locked visualizer"
            f" environment: {command!r}"
        )
      else:
        logger.info("Running shell command: %s", command)
        try:
          subprocess.run(command, shell=True, check=True, capture_output=True)
        except subprocess.CalledProcessError as e:
          logger.warning("Shell command failed: %s", e)

  db_init_clean = "\n".join(
      ln for ln in lines if not ln.strip().startswith("!")
  )
  logger.info("Executing DB init Python code...")
  # Released tasks use Colab's /content paths. The selected API release also
  # owns the default DBs and schemas; unrelated host /content trees must not be
  # mixed into its fixtures. Transform standalone Python path literals only,
  # preserving task JSON and embedded serialized fixture values byte-for-byte.
  tree = _RuntimePaths(api_root).visit(ast.parse(db_init_clean))
  ast.fix_missing_locations(tree)
  exec(compile(tree, "<visualizer-db-init>", "exec"), {"__builtins__": __builtins__})  # noqa: S102
  logger.info("DB initialization complete.")


# --- sys.path + discovery ---


def setup_api_sys_path(api_root: str) -> None:
  """Put the API packages (and Schemas/DBs/WS_DATA/workspace) on sys.path."""
  for p in [api_root, os.path.dirname(api_root)]:
    if p not in sys.path:
      sys.path.insert(0, p)

  content_dir = (
      os.path.dirname(api_root) if api_root.endswith("APIs") else api_root
  )
  for subdir in ["Schemas", "DBs", "WS_DATA", "workspace"]:
    p = os.path.join(content_dir, subdir)
    if p not in sys.path:
      sys.path.append(p)


def discover_all_modules(api_root: str) -> List[str]:
  """Every importable API package under api_root (all toolsets)."""
  return sorted(
      d
      for d in os.listdir(api_root)
      if os.path.isdir(os.path.join(api_root, d))
      and os.path.exists(os.path.join(api_root, d, "__init__.py"))
  )


def init_sample(
    sample_path: str, api_root: str, *, discover_tools: bool = True
) -> Tuple[List[str], Dict[str, Dict[str, Any]]]:
  """Load sample, run DB init, discover tools. Returns (modules, all_tools)."""
  sample = load_sample(sample_path)
  modules = extract_modules(sample)
  logger.info("Sample modules: %s", modules)

  setup_api_sys_path(api_root)

  db_init = extract_db_init_code(sample)
  run_db_init(db_init, api_root)

  all_tools = (
      discover_tools_from_code(api_root, modules) if discover_tools else {}
  )
  if discover_tools and not all_tools:
    logger.error("No tools discovered! Check module names and API_ROOT.")

  return modules, all_tools


# --- DB snapshots (pattern from register_db_state_endpoints) ---


def snapshot_db_state(mod_name: str) -> Any:
  """Current DB state of one module, minified when available.

  Returns the same representation serve_harness's /<mod>/_db_state endpoint
  serves: module.SimulationEngine.db.get_minified_state() with a raw-DB
  fallback, or None when the module has no SimulationEngine.db.DB.
  """
  try:
    db_module = importlib.import_module(f"{mod_name}.SimulationEngine.db")
  except (ImportError, AttributeError):
    return None
  if not hasattr(db_module, "DB"):
    return None
  get_min = getattr(db_module, "get_minified_state", None)
  if callable(get_min):
    try:
      return get_min()
    except Exception as e:  # noqa: BLE001
      logger.warning(
          "get_minified_state failed for %s: %s; using raw DB", mod_name, e
      )
  return db_module.DB


def snapshot_all(modules: List[str]) -> Dict[str, Any]:
  """{module: db_state} for every module that exposes a DB, JSON-safe copy."""
  states = {}
  for mod in modules:
    state = snapshot_db_state(mod)
    if state is not None:
      # Deep JSON round-trip: decouples from the live DB dict and coerces
      # non-JSON values (datetime, bytes) to strings in one pass.
      states[mod] = json.loads(json.dumps(state, default=str))
  return states
