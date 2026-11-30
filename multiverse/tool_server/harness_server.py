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
Harness-mode API server for MultiVerse.

Serves tool APIs for a single sample with:
  - Per-sample DB initialization (from sample JSON)
  - Tool call logging via /_control/call_log
  - Same endpoint pattern as the playground: POST /<toolset>/<tool_name>

Usage (inside Docker container):
    python -m multiverse.tool_server.harness_server --sample /content/tool_use_metadata.json
    python -m multiverse.tool_server.harness_server --sample /content/tool_use_metadata.json --port 8000 --control-port 8001

Usage (standalone, with APIs on local filesystem):
    MULTIVERSE_API_VERSION=v1.1.0 python -m multiverse.tool_server.harness_server --sample samples/sample_0.json
"""

# CRITICAL: Force eager Pydantic schema generation for LLM SDK types.
# See execution/task_runtime.py for the freezegun + deferred build conflict.
import os

os.environ.setdefault("DEFER_PYDANTIC_BUILD", "false")

# CRITICAL: Pre-import pandas before freezegun activates.
# Prevents segfault from freezegun + pandas timestamp C extension conflict.
import pandas  # noqa: F401
# CRITICAL: Pre-import pydantic (including v1 compat layer) before freezegun.
# freezegun patches date/datetime; if Pydantic v1's ConstrainedDate loads after
# that, it hits a metaclass conflict (date's metaclass is now FakeDateMeta).
import pydantic  # noqa: F401

try:
  import pydantic.v1  # noqa: F401
except Exception:
  pass

import argparse
from contextlib import asynccontextmanager
import json
import logging
import re
import subprocess
import sys
import threading
from typing import Any
from typing import Dict
from typing import List
from typing import Optional
from typing import Tuple

from fastapi import FastAPI
from multiverse_cli.release import get_api_version
from multiverse_cli.release import normalize_api_version
from multiverse_cli.release import validate_image_api_identity

from multiverse.schema.task_schema import normalize_task
from multiverse.tool_server.control import install_control_token_auth
from multiverse.tool_server.control import register_db_state_endpoints
from multiverse.tool_server.control import register_evaluator_control_endpoints
from multiverse.tool_server.dispatch import create_mcp_server as create_dispatch_mcp_server
from multiverse.tool_server.dispatch import register_rest_tool_endpoints
from multiverse.tool_server.filesystem import activate_agent_file_root
from multiverse.tool_server.filesystem import DEFAULT_AGENT_FILE_ROOT
from multiverse.tool_server.filesystem import prepare_agent_file_root
from multiverse.tool_server.serving import discover_tools_from_code
from multiverse.tool_server.simulation_time import configure_simulation_local_datetime
from multiverse.tool_server.simulation_time import configure_simulation_local_datetime_value
from multiverse.tool_server.surface import register_discovery_endpoints
from multiverse.tool_server.surface import register_schema_endpoints as _register_schema_endpoints
from multiverse.tool_server.trust import call_log
from multiverse.tool_server.trust import install_openclaw_admission_response_evidence
from multiverse.tool_server.trust import register_trust_endpoints
from multiverse.tool_server.trust import ToolCallAdmission
from multiverse.utils.db_init_filter import classify_db_init_shell_command
from multiverse.utils.db_init_filter import is_bundled_api_requirements_install
from multiverse.utils.db_init_filter import is_uv_bootstrap_install
from multiverse.utils.exception_log import configure as configure_exception_log
from multiverse.utils.exception_log import EXCEPTION_LOG_FILENAME

try:
  from multiverse.harnesses.openclaw.policy import validate_live_tool_surface
except ImportError:
  # docker/harness.Dockerfile vendors the dependency-free policy at top level.
  from tool_server_surface_policy import validate_live_tool_surface

_LOG_LEVEL = logging.getLevelNamesMapping().get(
    os.environ.get("LOG_LEVEL", "INFO").strip().upper(), logging.INFO
)
logging.basicConfig(level=_LOG_LEVEL)
logger = logging.getLogger("harness_server")

HARNESS_TYPE = os.environ.get("MULTIVERSE_HARNESS_TYPE", "").strip().lower()

_AGENT_FILE_ROOT = DEFAULT_AGENT_FILE_ROOT

# --- Sample loading ---


def load_sample(sample_path: str) -> dict:
  """Load a sample JSON file."""
  with open(sample_path, "r") as f:
    return json.load(f)


def _consume_bootstrap_secret(path: str, *, label: str) -> str:
  """Read and unlink a launch-only secret before agent traffic is possible."""
  try:
    with open(path, "rb") as file:
      raw = file.read(4097)
  except OSError as error:
    raise RuntimeError(f"{label} bootstrap secret is unavailable") from error
  if not raw or len(raw) > 4096 or b"\x00" in raw:
    raise RuntimeError(f"{label} bootstrap secret is invalid")
  try:
    value = raw.decode("utf-8").strip()
  except UnicodeDecodeError as error:
    raise RuntimeError(f"{label} bootstrap secret is invalid") from error
  if not value:
    raise RuntimeError(f"{label} bootstrap secret is invalid")
  try:
    os.unlink(path)
  except OSError as error:
    raise RuntimeError(
        f"{label} bootstrap secret could not be deleted after loading"
    ) from error
  return value


def extract_modules(sample: dict) -> List[str]:
  """Extract module/connector names from the task's available services."""
  sample = normalize_task(sample)
  env_config = sample.get("environment_config", {})
  tools = env_config.get("available_services", [])
  return [t["connector"].lower() for t in tools if t.get("connector")]


def extract_db_init_code(sample: dict) -> str:
  """Extract and assemble a sample's database initialization code.

  Read setup_code under environment_config.initialization, with
  support for separate setup cells. Prepend 'import os' and 'import json'
  defensively, matching the task runtime.
  """
  sample = normalize_task(sample)
  env_config = sample.get("environment_config", {})
  init = env_config.get("initialization", {})

  # Prefer the single initialization block.
  init_code = init.get("setup_code", "") or ""

  # Assemble separate setup cells when present.
  install = init.get("install_dependencies_and_clone_repos_code")

  if install:
    # V2 path
    db_init = (install or "") + "\nimport os\n" + (init_code or "")
  else:
    # V3 path
    db_init = "import os\n" + init_code

  # Defensive json import (matching task runtime preparation)
  if "import json" not in db_init and (
      "json.loads" in db_init or "json.load" in db_init
  ):
    db_init = "import json\n" + db_init

  return db_init


# --- DB initialization ---


# Shared with the eval-worker path (notebook_utils.execute_db_init) so both
# environments skip the same locked-env install commands.
_is_bundled_api_requirements_install = is_bundled_api_requirements_install
_is_uv_bootstrap_install = is_uv_bootstrap_install


def run_db_init(db_init: str, api_root: str):
  """Execute db_init code, matching the logic in notebook_utils.execute_db_init."""
  logger.info("Running DB initialization code...")

  lines = db_init.splitlines()

  # Handle shell commands (lines starting with !)
  for ln in lines:
    ln_stripped = ln.strip()
    if ln_stripped.startswith("!"):
      command = ln_stripped[1:].strip()
      classification = classify_db_init_shell_command(command)
      if classification == "skip_bundled":
        logger.info(
            "Skipping bundled API requirements install; the locked harness "
            "image already provides these dependencies."
        )
      elif classification == "skip_uv_bootstrap":
        logger.info(
            "Skipping uv bootstrap install; the locked harness image "
            "already provides uv."
        )
      elif classification == "forbidden_install":
        # Same rule as the eval-worker path (notebook_utils.execute_db_init):
        # the harness environment is locked, so an unexpected install must
        # fail loudly instead of being executed and its failure logged away.
        raise RuntimeError(
            "db_init attempted to install packages into the locked harness"
            f" environment: {command!r}"
        )
      else:
        logger.info(f"Running shell command: {command}")
        try:
          subprocess.run(command, shell=True, check=True, capture_output=True)
        except subprocess.CalledProcessError as e:
          logger.warning(f"Shell command failed: {e}")

  # Execute Python code (non-shell lines)
  db_init_clean = "\n".join(
      ln for ln in lines if not ln.strip().startswith("!")
  )
  logger.info("Executing DB init Python code...")
  exec(db_init_clean, {"__builtins__": __builtins__})
  logger.info("DB initialization complete.")


# --- Tool discovery and registration ---


def discover_tools(
    api_root: str, modules: List[str]
) -> Dict[str, Dict[str, Any]]:
  """Discover tools from API packages for serving to the end-user harness agent.

  Thin wrapper around the canonical multiverse.tool_server.serving discovery
  (shared with serve_apis): the served FDs are read from the committed
  Schemas/<module>.json — identical to what the bare harness agent sees, including
  the minified Google schemas — and execution is bound via each package's
  `_function_map`. Earlier this imported only `<mod>.<mod>` (missing sibling
  submodule tools) and served the code's full `.spec`, diverging from the JSON.

  Returns: {toolset: {tool_name: {"func": callable, "spec": dict}}}
  """
  return discover_tools_from_code(api_root, modules)


def register_tool_endpoints(
    app: FastAPI,
    toolset: str,
    tools: Dict[str, Any],
    tool_call_admission: ToolCallAdmission | None = None,
):
  """Register REST tool endpoints with the per-process dispatch settings."""
  register_rest_tool_endpoints(
      app,
      toolset,
      tools,
      harness_type=HARNESS_TYPE,
      agent_file_root=_AGENT_FILE_ROOT,
      tool_call_admission=tool_call_admission,
  )


# --- Control endpoints ---


def register_control_endpoints(
    app: FastAPI, tool_call_admission: ToolCallAdmission | None = None
):
  """Register trusted evidence plus evaluator-only control endpoints."""

  register_trust_endpoints(app, tool_call_admission)
  register_evaluator_control_endpoints(app)


def register_schema_endpoints(
    app: FastAPI, all_tools: Dict[str, Dict[str, Any]]
):
  """Register schema endpoints in the selected action-model schema dialect."""
  _register_schema_endpoints(
      app,
      all_tools,
      gemini_safe=_GEMINI_SAFE_SCHEMAS,
  )


# --- Sample initialization (shared by REST and MCP) ---


def setup_api_sys_path(api_root: str) -> None:
  """Put the API packages (and Schemas/DBs/WS_DATA/workspace) on sys.path.

  Mirrors task runtime preparation. Shared by the sample path (init_sample) and the
  no-sample all-tools path (init_all_tools).
  """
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
    sample_path: str,
    api_root: str,
    *,
    delete_after_load: bool = False,
) -> Tuple[List[str], Dict[str, Dict[str, Any]]]:
  """Load sample, run DB init, discover tools. Returns (modules, all_tools)."""
  sample = load_sample(sample_path)
  if "simulation_local_datetime" in sample:
    configure_simulation_local_datetime_value(
        sample.get("simulation_local_datetime")
    )
  else:
    # A task passed directly to the standalone server carries no projected
    # simulation_local_datetime. Derive it from the task's global context.
    configure_simulation_local_datetime(
        sample.get("user_simulation_metadata", {}).get(
            "global_context_variables"
        )
    )
  if delete_after_load:
    try:
      os.unlink(sample_path)
    except OSError as error:
      raise RuntimeError(
          "runtime sample could not be deleted after loading"
      ) from error
  modules = extract_modules(sample)
  logger.info(f"Sample modules: {modules}")

  setup_api_sys_path(api_root)

  # Run DB initialization
  db_init = extract_db_init_code(sample)
  run_db_init(db_init, api_root)

  # Discover tools
  all_tools = discover_tools(api_root, modules)
  if not all_tools:
    logger.error("No tools discovered! Check module names and API_ROOT.")

  return modules, all_tools


def init_all_tools(
    api_root: str,
) -> Tuple[List[str], Dict[str, Dict[str, Any]]]:
  """No-sample mode: discover every tool across all modules.

  DB init is intentionally skipped: func.spec is attached at import time by
  @tool_spec, independent of DB state, so the served schemas are identical to
  what a sample containing the module would expose. Used to emit a full
  all-tools schema dump via the existing /_control/tools[/mcp] endpoints.
  """
  setup_api_sys_path(api_root)
  modules = discover_all_modules(api_root)
  all_tools = discover_tools(api_root, modules)
  if not all_tools:
    logger.error("No tools discovered! Check API_ROOT.")
  return modules, all_tools


# --- REST App factory ---


def create_app(
    sample_path: str,
    api_root: str,
    modules: List[str] = None,
    all_tools: Dict = None,
    include_control: bool = True,
    tool_call_admission: ToolCallAdmission | None = None,
) -> FastAPI:
  """Create and configure the FastAPI application for a single sample.

  With include_control=False (the split-port deployment), this app carries
  ONLY the tool endpoints and disables the OpenAPI docs: the agent under
  test must not be able to enumerate or reach the eval control plane
  (call-log clearing, run_assertions exec) from the port it talks to.
  """

  if modules is None or all_tools is None:
    modules, all_tools = init_sample(sample_path, api_root)

  @asynccontextmanager
  async def lifespan(app: FastAPI):
    total = sum(len(t) for t in all_tools.values())
    print("\n" + "=" * 60, flush=True)
    print("HARNESS API SERVER READY", flush=True)
    print(f"Modules: {modules}", flush=True)
    print(f"Tools: {total}", flush=True)
    print(f"Call log: GET /_control/call_log", flush=True)
    print(f"Tool schemas: GET /_control/tools", flush=True)
    print("=" * 60 + "\n", flush=True)
    yield

  docs_kwargs = (
      {}
      if include_control
      else {"docs_url": None, "redoc_url": None, "openapi_url": None}
  )
  app = FastAPI(
      title="MultiVerse Harness Server",
      description=(
          "Per-sample API server with tool call logging for harness evaluation."
      ),
      lifespan=lifespan,
      **docs_kwargs,
  )
  if HARNESS_TYPE == "openclaw":
    install_openclaw_admission_response_evidence(app)

  tool_call_admission = tool_call_admission or ToolCallAdmission(
      enabled=HARNESS_TYPE == "openclaw"
  )

  for toolset, tools in all_tools.items():
    register_tool_endpoints(app, toolset, tools, tool_call_admission)

  # /discover is the AGENT-FACING API surface: the agent calls it to learn the
  # toolset. OpenClaw's generated SKILL.md uses `{rest}/discover` and exact
  # `/discover/<toolset>/<tool>` records for tool names and arguments.
  # These discovery routes stay on the agent app. The schema dump lives under
  # /_control/tools; control operations and per-module /_db_state stay gated.
  register_discovery_endpoints(app, all_tools)

  if include_control:
    register_db_state_endpoints(app, modules)
    register_control_endpoints(app, tool_call_admission)
    register_schema_endpoints(app, all_tools)

  return app


def create_control_app(
    modules: List[str],
    all_tools: Dict,
    token: str = None,
    tool_call_admission: ToolCallAdmission | None = None,
) -> FastAPI:
  """Eval control plane served on its own port (--control-port).

  Carries everything the evaluation side consumes — /_control/* (health,
  call_log, run_assertions), per-module /_db_state, discovery and schema
  endpoints — none of which the agent under test should reach. When `token`
  is set, every request except /_control/health must carry it in
  X-Control-Token (the agent shares the host network, so port separation
  alone is obscurity, not isolation).
  """
  app = FastAPI(title="MultiVerse Harness Control Plane")
  install_control_token_auth(app, token)

  register_db_state_endpoints(app, modules)
  register_control_endpoints(app, tool_call_admission)
  register_discovery_endpoints(app, all_tools)
  register_schema_endpoints(app, all_tools)
  return app


# --- MCP Server factory ---


# Gemini action models need the gemini-safe MCP schema dialect: their
# function-declaration proto validates schemas strictly and rejects the
# `type: ["null", X]` unions served to everyone else — opencode's google
# provider converts the union into an any_of whose null branch fails proto
# validation ("field predicate failed: $type == Type.ARRAY" /
# "any_of[0].items: missing field"). Gemini natively understands
# `nullable: true`, so keep that shape and remove `"default": null` to avoid
# AJV useDefaults injecting values into omitted arguments.
# MULTIVERSE_ACTION_MODEL is set by the lifecycle.
_GEMINI_SAFE_SCHEMAS = (
    "gemini" in os.environ.get("MULTIVERSE_ACTION_MODEL", "").lower()
)


def create_mcp_server(
    all_tools: Dict[str, Dict[str, Any]],
    host: str = "0.0.0.0",
    port: int = 9000,
):
  """Create the MCP server with the per-process MCP settings."""
  return create_dispatch_mcp_server(
      all_tools,
      agent_file_root=_AGENT_FILE_ROOT,
      gemini_safe_schemas=_GEMINI_SAFE_SCHEMAS,
      host=host,
      port=port,
  )


# --- Main ---


def resolve_api_root(
    api_root: Optional[str], api_version: Optional[str] = None
) -> str:
  """Resolve the selected public API runtime without cross-version fallback."""
  version = get_api_version(api_version)
  if (
      "MULTIVERSE_IMAGE_API_VERSION" in os.environ
      or "MULTIVERSE_API_CONTENT_TAR" in os.environ
  ):
    validate_image_api_identity(version, image_environment=os.environ)
  if api_root is not None:
    return api_root
  if os.path.exists("/content/APIs"):
    return "/content/APIs"
  # Host installs materialize the selected release into a verified cache. The
  # slim image already has /content/APIs and never imports the full CLI.
  from multiverse_cli.runtime import resolve_api_source_root

  return resolve_api_source_root(version)


if __name__ == "__main__":
  import uvicorn

  parser = argparse.ArgumentParser(description="MultiVerse Harness API Server")
  parser.add_argument("--api-version", type=normalize_api_version, default=None)
  parser.add_argument(
      "--sample",
      default=None,
      help=(
          "Path to sample JSON file (e.g., samples/sample_0.json). If omitted,"
          " serves all tools across all modules (no DB init) — for a full"
          " schema dump via /_control/tools[/mcp]."
      ),
  )
  parser.add_argument(
      "--delete-sample-after-load",
      action="store_true",
      help=(
          "Delete the one-time runtime bootstrap payload immediately after"
          " parsing it. Required by harness-mode runner deployments."
      ),
  )
  parser.add_argument(
      "--control-token-file",
      default=None,
      help=(
          "Launch-only file containing the control-plane token. The file is"
          " unlinked immediately after parsing."
      ),
  )
  parser.add_argument(
      "--api-root",
      default=None,
      help=(
          "Path to APIs directory. Default: /content/APIs (Docker) or"
          " auto-detect."
      ),
  )
  parser.add_argument(
      "--port", type=int, default=8000, help="REST API server port"
  )
  parser.add_argument("--host", default="0.0.0.0", help="Server host")
  parser.add_argument(
      "--mcp-port",
      type=int,
      default=None,
      help=(
          "MCP server port (SSE transport). If set, starts an MCP server"
          " alongside REST."
      ),
  )
  parser.add_argument(
      "--control-port",
      type=int,
      default=None,
      help=(
          "Serve the eval control plane (/_control/*, /_db_state, discovery)"
          " on this separate port and strip it — plus the OpenAPI docs —"
          " from the agent-facing REST app. Token auth via the CONTROL_TOKEN"
          " env var. Without this flag, everything stays on --port"
          " (single-app mode)."
      ),
  )
  parser.add_argument(
      "--provider-proxy-port",
      type=int,
      default=None,
      help=(
          "Trusted fixed-origin OpenRouter attempt-proxy port. The benchmark"
          " lifecycle enables this only for OpenRouter agent models."
      ),
  )
  parser.add_argument(
      "--provider-proxy-host",
      default="127.0.0.1",
      help=(
          "Provider-proxy bind host. Scored lifecycle calls use loopback on"
          " host networking and the private trusted bridge for OpenClaw."
      ),
  )
  args = parser.parse_args()

  control_token = (
      _consume_bootstrap_secret(args.control_token_file, label="control")
      if args.control_token_file
      else os.environ.get("CONTROL_TOKEN")
  )
  if args.control_token_file and not re.fullmatch(
      r"[0-9a-f]{32}", control_token
  ):
    raise RuntimeError("control bootstrap secret is invalid")
  _AGENT_FILE_ROOT = prepare_agent_file_root(
      os.environ.get("MULTIVERSE_AGENT_FILE_ROOT", DEFAULT_AGENT_FILE_ROOT)
  )

  os.environ["MULTIVERSE_API_VERSION"] = get_api_version(args.api_version)
  api_root = resolve_api_root(args.api_root, args.api_version)
  logger.info(f"API root: {api_root}")
  logger.info(f"Sample: {args.sample or '(none — all-tools mode)'}")

  # Configure exception logging — write alongside results if the directory exists.
  _results_dir = os.path.join(os.path.dirname(api_root), "results")
  if os.path.isdir(_results_dir):
    configure_exception_log(os.path.join(_results_dir, EXCEPTION_LOG_FILENAME))

  # Initialize once, share between REST and MCP. With a sample: that sample's
  # modules + DB init. Without: every module, no DB init (schema-dump mode).
  if args.sample:
    modules, all_tools = init_sample(
        args.sample,
        api_root,
        delete_after_load=args.delete_sample_after_load,
    )
  else:
    modules, all_tools = init_all_tools(api_root)

  try:
    validate_live_tool_surface(all_tools)
  except ValueError as error:
    # Fixed startup marker consumed by the trusted host runner. The detailed
    # schema error stays in the container log; it is never classified from
    # model/tool prose because the agent has not started yet.
    print("MULTIVERSE_SURFACE_SECURITY: manifest_mismatch", flush=True)
    raise RuntimeError("MultiVerse live tool surface is unapproved") from error

  # Tool modules and their DB state are now fully loaded.  From this point on,
  # relative files produced by tools (for example zira_download_attachment)
  # must land in the same per-sample scratch volume that upload tools are
  # permitted to consume.  Keeping /content out of that namespace preserves
  # the answer-key and credential boundary while allowing legitimate
  # download-then-upload workflows.
  _AGENT_FILE_ROOT = activate_agent_file_root(_AGENT_FILE_ROOT)

  if args.provider_proxy_port:
    from multiverse.providers.provider_proxy import create_openrouter_capacity_proxy

    provider_proxy = create_openrouter_capacity_proxy(
        host=args.provider_proxy_host,
        port=args.provider_proxy_port,
    )
    logger.info(
        "Starting trusted OpenRouter attempt proxy on %s:%s",
        args.provider_proxy_host,
        args.provider_proxy_port,
    )
    provider_proxy_thread = threading.Thread(
        target=provider_proxy.serve_forever, daemon=True
    )
    provider_proxy_thread.start()

  # Create REST app. With --control-port, the agent-facing app carries only
  # tool endpoints; the control plane runs on its own port below.
  tool_call_admission = ToolCallAdmission(enabled=HARNESS_TYPE == "openclaw")
  app = create_app(
      args.sample,
      api_root,
      modules=modules,
      all_tools=all_tools,
      include_control=not args.control_port,
      tool_call_admission=tool_call_admission,
  )

  if args.control_port:
    control_app = create_control_app(
        modules,
        all_tools,
        token=control_token,
        tool_call_admission=tool_call_admission,
    )
    control_port = args.control_port

    def run_control():
      logger.info(f"Starting control plane on {args.host}:{control_port}")
      uvicorn.run(
          control_app, host=args.host, port=control_port, log_level=_LOG_LEVEL
      )

    control_thread = threading.Thread(target=run_control, daemon=True)
    control_thread.start()

  # Start MCP server on separate port if requested
  if args.mcp_port:
    sse_app, mcp_host, mcp_port = create_mcp_server(
        all_tools, host=args.host, port=args.mcp_port
    )

    def run_mcp():
      logger.info(f"Starting MCP server on {mcp_host}:{mcp_port}")
      print(
          "\nMCP server:"
          f" SSE=http://{mcp_host}:{mcp_port}/sse;"
          f" Streamable HTTP=http://{mcp_host}:{mcp_port}/mcp",
          flush=True,
      )
      uvicorn.run(sse_app, host=mcp_host, port=mcp_port, log_level=_LOG_LEVEL)

    mcp_thread = threading.Thread(target=run_mcp, daemon=True)
    mcp_thread.start()

  uvicorn.run(app, host=args.host, port=args.port, log_level=_LOG_LEVEL)
