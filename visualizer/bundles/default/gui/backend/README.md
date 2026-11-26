# GUI backend

Starlette HTTP server that provides REST API access to all simulated services, with MCP support.

## Features

- Dynamic route generation from service `_function_map` definitions
- Single gateway for all services (no need to run separate servers)
- CORS support for frontend development
- Database state management (get/set/reset, and upload for several services at once)
- MCP (Model Context Protocol) support for integration with AI assistants

## Usage

```bash
# Run with specific services
uv run python -m gui.backend.run --services slick clock

# Run with all services
uv run python -m gui.backend.run

# Run on custom host/port
uv run python -m gui.backend.run --host 0.0.0.0 --port 8080

# Disable MCP endpoints
uv run python -m gui.backend.run --no-mcp
```

### Command-line arguments

| Argument | Default | Description |
|----------|---------|-------------|
| `--host` | `0.0.0.0` | Host to bind to |
| `--port` | `8000` | Port to bind to |
| `--services` | all | Space-separated list of services to load |
| `--reload` | off | Enable auto-reload for development |
| `--no-mcp` | off | Disable MCP (Model Context Protocol) endpoints |
| `--preload-db` | none | Path to a JSON file containing database state to preload at startup |

## API endpoints

### Core endpoints

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/health` | GET | Health check |
| `/api/time` | GET | Get the current (possibly frozen) time |
| `/api/config` | GET | Get runtime feature flags from environment variables |
| `/api/services` | GET | List all loaded services with their tools |
| `/api/services/{service}` | GET | Get service info with tool details |
| `/api/services/{service}/tools` | GET | List tools for a service |
| `/api/services/{service}/tools/{tool}` | POST | Call a tool |
| `/api/services/{service}/batch` | POST | Execute several tool calls in one request |

### State management

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/api/services/{service}/state` | GET | Get service database state |
| `/api/services/{service}/state` | PUT | Set service database state |
| `/api/services/{service}/state/reset` | POST | Reset database to default |
| `/api/upload-databases` | POST | Set the database state of several services from one JSON object |

### MCP (Model Context Protocol)

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/mcp/sse` | GET | MCP SSE connection endpoint |
| `/mcp/messages/` | POST | MCP message handling |

MCP tools are exposed as `{service}__{tool}` (e.g., `clock__show_matching_alarms`).

## Architecture

```
gui/backend/
├── __init__.py          # Package init
├── server.py            # Starlette HTTP server
│   ├── ServiceRegistry  # Discovers and loads services
│   ├── create_app()     # App factory with route configuration
│   └── Request handlers # Endpoint implementations
└── run.py               # Server startup script
```

The server uses the same service discovery mechanism as the MCP server:
1. Scans the `APIs/` directory for services
2. Loads each service's `_function_map`
3. Dynamically creates routes for each tool
4. Applies all decorators (auth, logging, error handling) via `__getattr__`

## MCP integration

When MCP is enabled (`--no-mcp` is not set), the server exposes an MCP endpoint at `/mcp/sse` that can be used by AI assistants like Claude Desktop or Cursor.

Tools are exposed with the naming convention `{service}__{tool}`, for example:
- `clock__show_matching_alarms`
- `slick__send_message`
- `gridwell_mail__list_messages`

To use with Claude Desktop, add to your config:
```json
{
  "mcpServers": {
    "multiverse": {
      "url": "http://localhost:8000/mcp/sse"
    }
  }
}
```
