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
Starlette HTTP Server for the simulated services.

This module provides a REST API gateway that dynamically exposes all simulated services.
It mirrors the MCP server pattern but for HTTP access from web frontends.

Features:
- Dynamic route generation from service _function_map
- Single gateway for all services
- CORS support for frontend development
"""

import os
import re
import secrets
import sys
import json
import copy
import asyncio
import importlib
import inspect
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Callable

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.cors import CORSMiddleware
from starlette.routing import Route, Mount
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, FileResponse
from starlette.staticfiles import StaticFiles

# Try to import MCP dependencies (optional)
try:
    import mcp.types as mcp_types
    from mcp.server.lowlevel import Server as MCPServer
    from mcp.server.sse import SseServerTransport
    MCP_AVAILABLE = True
except ImportError:
    MCP_AVAILABLE = False

# Try to import admin module (optional - can be removed)
try:
    from .admin import get_admin_routes
    ADMIN_AVAILABLE = True
except ImportError:
    ADMIN_AVAILABLE = False

# Add APIs directory to path for imports
PROJECT_ROOT = Path(__file__).parent.parent.parent
APIS_DIR = PROJECT_ROOT / "APIs"
FRONTEND_DIST = PROJECT_ROOT / "gui" / "frontend" / "dist"
sys.path.insert(0, str(APIS_DIR))

logger = logging.getLogger(__name__)
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)

# Stores raw runtime DB snapshots per service for use during reset.
_preloaded_initial_state: dict[str, dict] = {}


def _load_service_state(service_name, db_module, state, *, runtime_snapshot=False):
    """Load persisted state, or safely reimport a raw runtime snapshot.

    Calendar stores naive UTC datetimes in memory but local datetimes in its
    persisted files. Convert a snapshot copy to its persisted representation
    before load_state, which then applies the normal validation/load hooks.
    """
    state = copy.deepcopy(state)
    if runtime_snapshot and service_name == "gridwell_calendar":
        before_save = getattr(getattr(db_module, "DB_MANAGER", None), "on_before_save", None)
        if before_save is not None:
            before_save(state)
    if hasattr(db_module, "load_state"):
        db_module.load_state(state)
    else:
        db_module.DB.clear()
        db_module.DB.update(state)

# ---------------------------------------------------------------------------
# Time override — set via CURRENT_TIME env var (ISO 8601).
#
# Uses time-machine instead of freezegun because freezegun replaces
# datetime.datetime with FakeDatetime, which breaks pydantic-core's
# Rust-based validators ("'NoneType' object cannot be interpreted as an
# integer").  time-machine patches at the C level and keeps the real
# datetime class intact, so pydantic works everywhere.
#
# Activated AFTER DB loading to avoid breaking Pydantic date coercion
# during database hydration.
# ---------------------------------------------------------------------------
_time_freezer = None  # active time_machine.travel instance (or None)
_current_time_raw: str | None = None  # original CURRENT_TIME value for /api/time


class PlaygroundAuthMiddleware(BaseHTTPMiddleware):
    """Require the private credential assigned by the visualizer manager."""

    async def dispatch(self, request: Request, call_next):
        expected = os.environ.get("MULTIVERSE_PLAYGROUND_TOKEN", "")
        supplied = request.headers.get("x-multiverse-playground-token", "")
        if not expected:
            return JSONResponse(
                {"error": "Playground credential is not configured"},
                status_code=503,
            )
        if not supplied or not secrets.compare_digest(supplied, expected):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        return await call_next(request)


def _start_frozen_time(current_date: str):
    """Start time-machine time freeze. Call AFTER DB loading."""
    global _time_freezer, _current_time_raw
    import time_machine

    _current_time_raw = current_date
    _time_freezer = time_machine.travel(current_date, tick=True)
    _time_freezer.start()
    logger.info(f"Time frozen at: {current_date} (time-machine)")


class ServiceRegistry:
    """
    Registry of all available services and their tools.

    Discovers services by scanning the APIs directory and loading
    their _function_map definitions.
    """

    def __init__(self):
        self.services: Dict[str, Dict] = {}
        self._excluded_dirs = {
            "service_template",
            "__pycache__",
            ".git"
        }

    def discover_services(self) -> List[str]:
        """
        Scan the APIs directory and discover all available services.

        Returns:
            List of discovered service names
        """
        discovered = []

        for item in APIS_DIR.iterdir():
            if not item.is_dir():
                continue
            if item.name.startswith("_") or item.name.startswith("."):
                continue
            if item.name in self._excluded_dirs:
                continue

            # Check if it has __init__.py (is a valid package)
            init_file = item / "__init__.py"
            if not init_file.exists():
                continue

            discovered.append(item.name)

        return sorted(discovered)

    def load_service(self, service_name: str) -> Dict:
        """
        Load a service's function map and metadata.

        Args:
            service_name: Name of the service to load

        Returns:
            Service info dict with function_map and metadata
        """
        if service_name in self.services:
            return self.services[service_name]

        try:
            # Import the service module
            module = importlib.import_module(service_name)

            # Get the function map
            function_map = getattr(module, "_function_map", None)
            if function_map is None:
                raise ValueError(f"Service '{service_name}' has no _function_map")

            # Try to load schema for additional metadata
            schema_path = PROJECT_ROOT / "Schemas" / f"{service_name}.json"
            schema = None
            if schema_path.exists():
                with open(schema_path, 'r') as f:
                    schema = json.load(f)

            service_info = {
                "name": service_name,
                "module": module,
                "function_map": function_map,
                "schema": schema,
                "tools": list(function_map.keys())
            }

            self.services[service_name] = service_info
            logger.info(f"Loaded service '{service_name}' with {len(function_map)} tools")

            return service_info

        except ImportError as e:
            logger.error(f"Failed to import service '{service_name}': {e}")
            raise
        except Exception as e:
            logger.error(f"Failed to load service '{service_name}': {e}")
            raise

    def load_all_services(self) -> Dict[str, Dict]:
        """Load all discovered services."""
        service_names = self.discover_services()

        for name in service_names:
            try:
                self.load_service(name)
            except Exception as e:
                logger.warning(f"Skipping service '{name}': {e}")

        return self.services

    def get_tool_function(self, service_name: str, tool_name: str) -> Callable:
        """
        Get the actual function for a tool.

        Args:
            service_name: Name of the service
            tool_name: Name of the tool

        Returns:
            The callable function
        """
        service = self.services.get(service_name)
        if not service:
            raise ValueError(f"Service '{service_name}' not loaded")

        function_map = service["function_map"]
        if tool_name not in function_map:
            raise ValueError(f"Tool '{tool_name}' not found in service '{service_name}'")

        # Get the function via __getattr__ which applies decorators
        module = service["module"]
        return getattr(module, tool_name)


# Global registry instance
registry = ServiceRegistry()

# =============================================================================
# Request Handlers
# =============================================================================

async def health_check(request: Request) -> JSONResponse:
    """Health check endpoint."""
    return JSONResponse({
        "status": "ok",
        "services_loaded": len(registry.services)
    })


async def get_time(request: Request) -> JSONResponse:
    """Return the current (possibly frozen) time."""
    now = datetime.now(timezone.utc)
    response: dict = {
        "current_time": now.isoformat(),
        "is_overridden": _time_freezer is not None,
    }
    if _current_time_raw:
        tz_match = re.search(r'([+-]\d{2}:\d{2})$', _current_time_raw)
        if tz_match:
            response["timezone_offset"] = tz_match.group(1)
        elif _current_time_raw.endswith('Z'):
            response["timezone_offset"] = "+00:00"
    return JSONResponse(response)


async def get_config(request: Request) -> JSONResponse:
    """Return runtime feature flags from environment variables."""
    return JSONResponse({
        "mutation_warning_enabled": os.environ.get("MUTATION_WARNING_ENABLED", "").lower() in ("1", "true", "yes"),
    })


async def serve_frontend(request: Request) -> FileResponse:
    """Serve the native touch icon or the frontend SPA for non-API routes."""
    name = "apple-touch-icon.png" if request.url.path == "/apple-touch-icon.png" else "index.html"
    path = FRONTEND_DIST / name
    if path.is_file():
        return FileResponse(path)
    else:
        return JSONResponse(
            {"error": "Frontend not built. Run 'npm run build' in gui/frontend/"},
            status_code=404
        )


async def list_services(request: Request) -> JSONResponse:
    """List all available services."""
    return JSONResponse({
        "services": [
            {
                "name": name,
                "tool_count": len(info["tools"]),
                "tools": info["tools"]
            }
            for name, info in registry.services.items()
        ]
    })


async def get_service_info(request: Request) -> JSONResponse:
    """Get detailed info about a specific service."""
    service_name = request.path_params["service_name"]

    if service_name not in registry.services:
        return JSONResponse(
            {"error": f"Service '{service_name}' not found"},
            status_code=404
        )

    service = registry.services[service_name]

    # Build tool info from schema if available
    tools_info = []
    schema_by_name = {}
    if service["schema"]:
        schema_by_name = {t["name"]: t for t in service["schema"]}

    for tool_name in service["tools"]:
        tool_info = {"name": tool_name}
        if tool_name in schema_by_name:
            schema = schema_by_name[tool_name]
            tool_info["description"] = schema.get("description", "")
            tool_info["parameters"] = schema.get("parameters", {})
        else:
            # Fall back to .spec attribute from @tool_spec decorator
            try:
                func = registry.get_tool_function(service_name, tool_name)
                spec = getattr(func, 'spec', None)
                if spec:
                    spec_dict = dict(spec) if not isinstance(spec, dict) else spec
                    tool_info["description"] = spec_dict.get("description", "")
                    if "parameters" in spec_dict:
                        tool_info["parameters"] = spec_dict["parameters"]
            except Exception as e:
                logger.warning(f"Could not load spec for {service_name}.{tool_name}: {e}")
        tools_info.append(tool_info)

    return JSONResponse({
        "name": service_name,
        "tools": tools_info
    })


async def list_service_tools(request: Request) -> JSONResponse:
    """List all tools for a service."""
    service_name = request.path_params["service_name"]

    if service_name not in registry.services:
        return JSONResponse(
            {"error": f"Service '{service_name}' not found"},
            status_code=404
        )

    return JSONResponse({"tools": registry.services[service_name]["tools"]})


async def call_tool(request: Request) -> JSONResponse:
    """
    Call a tool on a service.

    This is the main endpoint for executing service functions.
    """
    service_name = request.path_params["service_name"]
    tool_name = request.path_params["tool_name"]

    if service_name not in registry.services:
        return JSONResponse(
            {"error": f"Service '{service_name}' not found"},
            status_code=404
        )

    service = registry.services[service_name]
    if tool_name not in service["tools"]:
        return JSONResponse(
            {"error": f"Tool '{tool_name}' not found in service '{service_name}'"},
            status_code=404
        )

    # Parse request body
    try:
        body = await request.json()
        params = body.get("params", {})
    except Exception:
        params = {}

    try:
        # Get the function (with all decorators applied)
        func = registry.get_tool_function(service_name, tool_name)

        # Call the function
        if inspect.iscoroutinefunction(func):
            result = await func(**params)
        else:
            result = func(**params)

        return JSONResponse({"result": result})

    except TypeError as e:
        # Usually means wrong parameters
        return JSONResponse(
            {"error": f"Invalid parameters: {e}"},
            status_code=400
        )
    except Exception as e:
        logger.error(f"Error calling {service_name}.{tool_name}: {e}", exc_info=True)
        return JSONResponse(
            {"error": f"Tool execution failed: {type(e).__name__}: {e}"},
            status_code=500
        )


async def batch_call_tools(request: Request) -> JSONResponse:
    """
    Execute multiple tool calls in a single request.

    Request body: {"calls": [{"tool_name": "...", "arguments": {...}}, ...]}
    Response: {"results": [{"success": true, "result": ...}, ...]}
    """
    service_name = request.path_params["service_name"]

    if service_name not in registry.services:
        return JSONResponse(
            {"error": f"Service '{service_name}' not found"},
            status_code=404
        )

    try:
        body = await request.json()
        calls = body.get("calls", [])
    except Exception:
        return JSONResponse(
            {"error": "Invalid JSON in request body"},
            status_code=400
        )

    if not isinstance(calls, list):
        return JSONResponse(
            {"error": "'calls' must be an array"},
            status_code=400
        )

    service = registry.services[service_name]

    async def run_one(call: dict) -> dict:
        tool_name = call.get("tool_name", "")
        arguments = call.get("arguments", {})

        if tool_name not in service["tools"]:
            return {"success": False, "error": f"Tool '{tool_name}' not found"}

        try:
            func = registry.get_tool_function(service_name, tool_name)
            if inspect.iscoroutinefunction(func):
                result = await func(**arguments)
            else:
                # Offload sync work to a worker thread so CPU-heavy calls (e.g.
                # Pydantic validation in pydantic-core) can overlap — pydantic-core
                # releases the GIL for parts of validation, giving real speedup
                # despite Python-level GIL contention elsewhere.
                result = await asyncio.to_thread(lambda: func(**arguments))
            return {"success": True, "result": result}
        except Exception as e:
            return {"success": False, "error": f"{type(e).__name__}: {e}"}

    results = await asyncio.gather(*(run_one(call) for call in calls))
    return JSONResponse({"results": results})


async def get_service_state(request: Request) -> JSONResponse:
    """Get the current database state for a service."""
    service_name = request.path_params["service_name"]

    if service_name not in registry.services:
        return JSONResponse(
            {"error": f"Service '{service_name}' not found"},
            status_code=404
        )

    try:
        db_module = importlib.import_module(f"{service_name}.SimulationEngine.db")

        # Prefer minified state if available
        if hasattr(db_module, 'get_minified_state'):
            state = db_module.get_minified_state()
        elif hasattr(db_module, 'DB'):
            state = db_module.DB
        else:
            return JSONResponse(
                {"error": f"Service '{service_name}' has no database"},
                status_code=500
            )

        return JSONResponse({"state": state})

    except ImportError:
        return JSONResponse(
            {"error": f"Service '{service_name}' has no database module"},
            status_code=404
        )


async def reset_service_state(request: Request) -> JSONResponse:
    """Reset a service's database to its default state."""
    service_name = request.path_params["service_name"]

    if service_name not in registry.services:
        return JSONResponse(
            {"error": f"Service '{service_name}' not found"},
            status_code=404
        )

    try:
        db_module = importlib.import_module(f"{service_name}.SimulationEngine.db")

        # Prefer preloaded initial state if available (from --preload-db)
        if service_name in _preloaded_initial_state:
            default_state = copy.deepcopy(_preloaded_initial_state[service_name])
        else:
            # Fall back to default DB file
            default_db_path = PROJECT_ROOT / "DBs" / f"{_get_default_db_name(service_name)}.json"

            if not default_db_path.exists():
                return JSONResponse(
                    {"error": f"Default database not found for '{service_name}'"},
                    status_code=404
                )

            with open(default_db_path, 'r') as f:
                default_state = json.load(f)

        _load_service_state(
            service_name, db_module, default_state,
            runtime_snapshot=service_name in _preloaded_initial_state,
        )

        return JSONResponse({"status": "reset", "service": service_name})

    except ImportError:
        return JSONResponse(
            {"error": f"Service '{service_name}' has no database module"},
            status_code=404
        )


async def set_service_state(request: Request) -> JSONResponse:
    """Set the database state for a service."""
    service_name = request.path_params["service_name"]

    if service_name not in registry.services:
        return JSONResponse(
            {"error": f"Service '{service_name}' not found"},
            status_code=404
        )

    try:
        body = await request.json()
        new_state = body.get("state")

        if new_state is None:
            return JSONResponse(
                {"error": "Missing 'state' in request body"},
                status_code=400
            )

        db_module = importlib.import_module(f"{service_name}.SimulationEngine.db")

        # Prefer load_state (goes through DbManager so post-load hooks fire,
        # e.g. syncing CURRENT_USER_ID from the loaded scenario). Fall back to
        # direct DB mutation for services that don't expose it.
        if hasattr(db_module, 'load_state'):
            db_module.load_state(new_state)
            return JSONResponse({"status": "updated", "service": service_name})
        elif hasattr(db_module, 'DB'):
            db_module.DB.clear()
            db_module.DB.update(new_state)
            return JSONResponse({"status": "updated", "service": service_name})
        else:
            return JSONResponse(
                {"error": f"Service '{service_name}' has no writable database"},
                status_code=400
            )

    except json.JSONDecodeError:
        return JSONResponse(
            {"error": "Invalid JSON in request body"},
            status_code=400
        )
    except ImportError:
        return JSONResponse(
            {"error": f"Service '{service_name}' has no database module"},
            status_code=404
        )


# =============================================================================
# Database Upload Endpoint
# =============================================================================

async def upload_databases(request: Request) -> JSONResponse:
    """
    Upload a JSON database file containing multiple app databases.

    Accepts a JSON body of the form {"gridwell_mail": {...}, "photogram": {...}, ...}
    where each key is a service/app name and each value is the full database object.
    For each key, loads the service if not already loaded, then sets its database state.
    The visualizer marks raw in-memory snapshots with X-MultiVerse-State-Format;
    ordinary JSON uploads retain the persisted-file loading semantics.
    Returns the list of successfully loaded app names.
    """
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return JSONResponse(
            {"error": "Invalid JSON in request body"},
            status_code=400
        )

    if not isinstance(body, dict):
        return JSONResponse(
            {"error": "Request body must be a JSON object mapping service names to database objects"},
            status_code=400
        )

    state_format = request.headers.get("x-multiverse-state-format", "persisted")
    if state_format not in ("persisted", "runtime-snapshot"):
        return JSONResponse({"error": "Unsupported state format"}, status_code=400)

    loaded_apps = []
    errors = {}
    modules = {}
    original_states = {}

    # Validate every target and retain a full rollback snapshot before changing
    # any service. A failed multi-service switch must not leave a mixed state.
    for service_name in body:
        try:
            if service_name not in registry.services:
                registry.load_service(service_name)
            db_module = importlib.import_module(f"{service_name}.SimulationEngine.db")
            if not hasattr(db_module, 'DB'):
                errors[service_name] = "Service has no rollback-capable database"
                continue
            if not hasattr(db_module, 'load_state') and not hasattr(db_module, 'DB'):
                errors[service_name] = "Service has no writable database"
                continue
            modules[service_name] = db_module
            original_states[service_name] = copy.deepcopy(dict(db_module.DB))
        except Exception as e:
            errors[service_name] = str(e)

    if not errors:
        for service_name, db_state in body.items():
            db_module = modules[service_name]
            try:
                _load_service_state(
                    service_name, db_module, db_state,
                    runtime_snapshot=state_format == "runtime-snapshot",
                )
                loaded_apps.append(service_name)
            except Exception as e:
                errors[service_name] = str(e)
                break

    if errors:
        for service_name, original_state in original_states.items():
            db_module = modules[service_name]
            try:
                _load_service_state(
                    service_name, db_module, original_state, runtime_snapshot=True,
                )
            except Exception:
                logger.exception("Could not roll back %s after failed upload", service_name)
        return JSONResponse(
            {"loaded_apps": [], "errors": errors}, status_code=409
        )

    for service_name in body:
        _preloaded_initial_state[service_name] = copy.deepcopy(dict(modules[service_name].DB))
    return JSONResponse({"loaded_apps": loaded_apps})


# =============================================================================
# Helper Functions
# =============================================================================

def _get_default_db_name(service_name: str) -> str:
    """Convert service name to default DB filename."""
    # Convert snake_case to CamelCase and add 'DefaultDB'
    parts = service_name.split('_')
    camel = ''.join(part.capitalize() for part in parts)
    return f"{camel}DefaultDB"


# =============================================================================
# App Factory
# =============================================================================

def create_app(
    services: Optional[List[str]] = None,
    cors_origins: Optional[List[str]] = None,
    enable_mcp: bool = False,
    enable_admin: bool = True,
    preload_db: Optional[str] = None,
) -> Starlette:
    """
    Create and configure the Starlette application.

    Args:
        services: List of services to load (None = all services)
        cors_origins: Allowed CORS origins (None = permissive defaults)
        enable_mcp: Whether to enable MCP (Model Context Protocol) endpoints
        enable_admin: Whether to enable admin endpoints at /admin/*

    Returns:
        Configured Starlette application
    """

    # Configure CORS
    if cors_origins is None:
        cors_origins = [
            "http://localhost:3000",     # React dev server
            "http://localhost:5173",     # Vite dev server
            "http://127.0.0.1:3000",
            "http://127.0.0.1:5173",
            "http://0.0.0.0:3000",
            "http://0.0.0.0:5173",
        ]

    middleware = [
        Middleware(PlaygroundAuthMiddleware),
        Middleware(
            CORSMiddleware,
            allow_origins=cors_origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )
    ]

    # Define routes
    routes = [
        # Core endpoints
        Route("/health", health_check, methods=["GET"]),
        Route("/api/time", get_time, methods=["GET"]),
        Route("/api/config", get_config, methods=["GET"]),
        Route("/api/services", list_services, methods=["GET"]),
        Route("/api/services/{service_name}", get_service_info, methods=["GET"]),
        Route("/api/services/{service_name}/tools", list_service_tools, methods=["GET"]),
        Route("/api/services/{service_name}/tools/{tool_name}", call_tool, methods=["POST"]),

        # State endpoints
        Route("/api/services/{service_name}/state", get_service_state, methods=["GET"]),
        Route("/api/services/{service_name}/state", set_service_state, methods=["PUT"]),
        Route("/api/services/{service_name}/state/reset", reset_service_state, methods=["POST"]),

        # Batch tool calls
        Route("/api/services/{service_name}/batch", batch_call_tools, methods=["POST"]),

        # Database upload
        Route("/api/upload-databases", upload_databases, methods=["POST"]),
    ]

    if FRONTEND_DIST.exists():
        routes.insert(0, Mount("/assets", app=StaticFiles(directory=str(FRONTEND_DIST / "assets")), name="assets"))
        if (FRONTEND_DIST / "icons").exists():
            routes.insert(0, Mount("/icons", app=StaticFiles(directory=str(FRONTEND_DIST / "icons")), name="icons"))

    # Admin endpoints (if enabled and admin module is available)
    if enable_admin:
        if ADMIN_AVAILABLE:
            admin_routes = get_admin_routes(registry)
            routes.extend(admin_routes)
            logger.info("Admin endpoints enabled at /admin/...")
        else:
            logger.info("Admin module not available - admin endpoints disabled")

    # MCP endpoints (if enabled)
    mcp_server = None
    if enable_mcp:
        if not MCP_AVAILABLE:
            logger.warning("MCP requested but mcp library not installed. Install with: pip install 'mcp[cli]'")
        else:
            # Create MCP server instance
            mcp_server = MCPServer(name="MultiVerseMCPServer", version="1.0.0")

            # Set up MCP handlers
            @mcp_server.list_tools()
            async def mcp_list_tools() -> list:
                """List all tools from all loaded services."""
                tools = []
                for service_name, service_info in registry.services.items():
                    schema = service_info.get("schema") or []
                    schema_by_name = {t["name"]: t for t in schema}

                    for tool_name in service_info["tools"]:
                        # Build MCP tool definition
                        tool_def = {
                            "name": f"{service_name}__{tool_name}",
                            "description": f"[{service_name}] ",
                        }

                        if tool_name in schema_by_name:
                            s = schema_by_name[tool_name]
                            tool_def["description"] += s.get("description", "")
                            # Convert parameters to inputSchema
                            if "parameters" in s:
                                tool_def["inputSchema"] = s["parameters"]
                            else:
                                tool_def["inputSchema"] = {"type": "object", "properties": {}}
                        else:
                            tool_def["inputSchema"] = {"type": "object", "properties": {}}

                        tools.append(mcp_types.Tool.model_validate(tool_def))
                return tools

            @mcp_server.call_tool()
            async def mcp_call_tool(name: str, arguments: dict) -> list:
                """Call a tool via MCP."""
                # Parse service__tool format
                if "__" not in name:
                    raise ValueError(f"Invalid tool name format: {name}. Expected 'service__tool'")

                service_name, tool_name = name.split("__", 1)

                if service_name not in registry.services:
                    raise ValueError(f"Service '{service_name}' not found")

                service = registry.services[service_name]
                if tool_name not in service["tools"]:
                    raise ValueError(f"Tool '{tool_name}' not found in service '{service_name}'")

                try:
                    func = registry.get_tool_function(service_name, tool_name)

                    if inspect.iscoroutinefunction(func):
                        result = await func(**arguments)
                    else:
                        result = func(**arguments)

                    result_text = json.dumps(result, indent=2, default=str)
                    return [mcp_types.TextContent(type="text", text=result_text)]

                except Exception as e:
                    logger.error(f"MCP error calling {service_name}.{tool_name}: {e}", exc_info=True)
                    error_content = {"error": type(e).__name__, "message": str(e)}
                    return [mcp_types.TextContent(type="text", text=json.dumps(error_content, indent=2))]

            # Create SSE transport
            sse_transport = SseServerTransport("/mcp/messages/")

            async def handle_mcp_sse(request):
                """Handle MCP SSE connections."""
                async with sse_transport.connect_sse(request.scope, request.receive, request._send) as streams:
                    await mcp_server.run(
                        streams[0],
                        streams[1],
                        mcp_server.create_initialization_options()
                    )
                return Response()

            # Add MCP routes
            routes.extend([
                Route("/mcp/sse", endpoint=handle_mcp_sse, methods=["GET"]),
                Mount("/mcp/messages/", app=sse_transport.handle_post_message),
            ])
            logger.info("MCP endpoints enabled at /mcp/sse")

    if FRONTEND_DIST.exists():
        routes.append(Route("/{path:path}", serve_frontend, methods=["GET"]))
        logger.info(f"Frontend static files will be served from {FRONTEND_DIST}")

    @asynccontextmanager
    async def lifespan(app):
        """Load services on startup."""
        if services:
            for service_name in services:
                try:
                    registry.load_service(service_name)
                except Exception as e:
                    logger.error(f"Failed to load service '{service_name}': {e}")
        else:
            registry.load_all_services()

        logger.info(f"Loaded {len(registry.services)} services")

        # Preload database state from JSON file if specified
        if preload_db:
            try:
                with open(preload_db, 'r') as f:
                    db_data = json.load(f)
                loaded = []
                for svc_name, db_state in db_data.items():
                    try:
                        if svc_name not in registry.services:
                            registry.load_service(svc_name)
                        db_module = importlib.import_module(f"{svc_name}.SimulationEngine.db")
                        if hasattr(db_module, 'DB'):
                            db_module.DB.clear()
                            db_module.DB.update(db_state)
                            loaded.append(svc_name)
                        else:
                            logger.warning(f"Preload: service '{svc_name}' has no DB")
                    except Exception as e:
                        logger.error(f"Preload: failed to set state for '{svc_name}': {e}")
                # Store initial preloaded state for reset support (deepcopy to prevent mutation via shared refs)
                _preloaded_initial_state.update(copy.deepcopy(db_data))
                logger.info(f"Preloaded database for {len(loaded)} services: {', '.join(loaded)}")
            except Exception as e:
                logger.error(f"Failed to preload database from '{preload_db}': {e}")

        # Freeze time AFTER DB loading to avoid breaking Pydantic date coercion during database hydration
        current_time_env = os.environ.get("CURRENT_TIME", "").strip()
        if current_time_env:
            _start_frozen_time(current_time_env)

        yield

    app = Starlette(
        routes=routes,
        middleware=middleware,
        lifespan=lifespan
    )

    return app


# Create default app instance
app = create_app()
