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
Run the GUI backend server.

Usage:
    python -m gui.backend.run                         # Run with all services
    python -m gui.backend.run --services gridwell_mail slick  # Run with specific services
    python -m gui.backend.run --port 8080             # Run on custom port
"""

import argparse
import os
import sys
from pathlib import Path

# Add project root and APIs to path
PROJECT_ROOT = Path(__file__).parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / "APIs"))


def main():
    parser = argparse.ArgumentParser(
        description="Run the GUI backend server"
    )
    parser.add_argument(
        "--host",
        default="0.0.0.0",
        help="Host to bind to (default: 0.0.0.0)"
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8000,
        help="Port to bind to (default: 8000)"
    )
    parser.add_argument(
        "--services",
        nargs="+",
        default=None,
        help="Specific services to load (default: all)"
    )
    parser.add_argument(
        "--reload",
        action="store_true",
        help="Enable auto-reload for development"
    )
    parser.add_argument(
        "--no-mcp",
        action="store_true",
        help="Disable MCP (Model Context Protocol) endpoints at /mcp/sse"
    )
    parser.add_argument(
        "--preload-db",
        default=None,
        help="Path to a JSON file containing database state to preload at startup"
    )

    args = parser.parse_args()

    # CLI --services takes priority; fall back to GYM_SERVICES env var
    services = args.services
    if services is None:
        env_services = os.environ.get("GYM_SERVICES", "").strip()
        if env_services:
            services = [s.strip() for s in env_services.split(",") if s.strip()]

    import uvicorn
    from gui.backend.server import create_app

    preload_db_path = args.preload_db

    server_app = create_app(
        services=services,
        enable_mcp=not args.no_mcp,
        preload_db=preload_db_path,
    )

    print(f"\nStarting GUI Backend Server")
    print(f"  Host: {args.host}")
    print(f"  Port: {args.port}")
    print(f"  Services: {'all' if not services else ', '.join(services)}")
    print(f"  MCP: {'enabled' if not args.no_mcp else 'disabled'}")
    print(f"\nEndpoints:")
    print(f"  Health Check: http://{args.host}:{args.port}/health")
    print(f"  Services:     http://{args.host}:{args.port}/api/services")
    if not args.no_mcp:
        print(f"  MCP SSE:      http://{args.host}:{args.port}/mcp/sse")
    print()

    uvicorn.run(
        server_app,
        host=args.host,
        port=args.port,
    )


if __name__ == "__main__":
    main()