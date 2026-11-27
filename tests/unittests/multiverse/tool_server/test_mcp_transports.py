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

"""Transport regressions for the agent-facing MultiVerse MCP server."""

import asyncio
from contextlib import asynccontextmanager
from contextlib import contextmanager
import socket
import threading
import time

import httpx
from mcp import ClientSession
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.streamable_http import StreamableHTTPServerTransport
import uvicorn

from multiverse.tool_server.dispatch import create_mcp_server


def _probe_tools():

  def ping(value: str):
    return {"echo": value}

  return {
      "probe": {
          "ping": {
              "func": ping,
              "spec": {
                  "description": "Echo one value",
                  "parameters": {
                      "type": "object",
                      "properties": {"value": {"type": "string"}},
                      "required": ["value"],
                      "additionalProperties": False,
                  },
              },
          }
      }
  }


@asynccontextmanager
async def _running_lifespan(app):
  """Drive a raw ASGI application's lifespan beside in-process requests."""
  incoming = asyncio.Queue()
  outgoing = asyncio.Queue()

  async def receive():
    return await incoming.get()

  async def send(message):
    await outgoing.put(message)

  task = asyncio.create_task(
      app({"type": "lifespan", "asgi": {"version": "3.0"}}, receive, send)
  )
  await incoming.put({"type": "lifespan.startup"})
  startup = await outgoing.get()
  assert startup == {"type": "lifespan.startup.complete"}
  try:
    yield
  finally:
    await incoming.put({"type": "lifespan.shutdown"})
    shutdown = await outgoing.get()
    assert shutdown == {"type": "lifespan.shutdown.complete"}
    await task


@contextmanager
def _running_uvicorn(app):
  """Serve a raw ASGI app on a kernel-selected loopback port."""
  listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
  listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
  listener.bind(("127.0.0.1", 0))
  listener.listen()
  port = listener.getsockname()[1]
  server = uvicorn.Server(
      uvicorn.Config(app, log_level="warning", lifespan="on", ws="none")
  )
  thread = threading.Thread(
      target=server.run,
      kwargs={"sockets": [listener]},
      daemon=True,
  )
  thread.start()
  deadline = time.monotonic() + 5
  while not server.started and thread.is_alive():
    if time.monotonic() >= deadline:
      raise TimeoutError("test MCP server did not start")
    time.sleep(0.01)
  if not server.started:
    raise RuntimeError("test MCP server exited during startup")
  try:
    yield f"http://127.0.0.1:{port}"
  finally:
    server.should_exit = True
    thread.join(timeout=5)
    listener.close()
    assert not thread.is_alive()


def test_streamable_http_keeps_calls_in_one_initialized_session(tmp_path):
  """Separate HTTP requests must not become fresh, uninitialized MCP sessions."""
  app, _, _ = create_mcp_server(
      _probe_tools(),
      agent_file_root=str(tmp_path),
      gemini_safe_schemas=False,
  )

  async def exercise():
    async with _running_lifespan(app):
      http_client = httpx.AsyncClient(
          transport=httpx.ASGITransport(app=app),
          base_url="http://multiverse.invalid",
      )
      async with http_client:
        async with streamable_http_client(
            "http://multiverse.invalid/mcp",
            http_client=http_client,
        ) as (read_stream, write_stream, get_session_id):
          async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            assert get_session_id()
            listed = await session.list_tools()
            assert [tool.name for tool in listed.tools] == ["probe_ping"]

            first = await session.call_tool("probe_ping", {"value": "first"})
            second = await session.call_tool("probe_ping", {"value": "second"})

            assert first.isError is False
            assert second.isError is False
            assert first.content[0].text == '{"echo": "first"}'
            assert second.content[0].text == '{"echo": "second"}'

  asyncio.run(exercise())


def test_same_session_delete_waits_for_an_earlier_post(tmp_path, monkeypatch):
  """DELETE must not terminate streams belonging to an earlier POST."""
  app, _, _ = create_mcp_server(
      _probe_tools(),
      agent_file_root=str(tmp_path),
      gemini_safe_schemas=False,
  )
  post_entered = asyncio.Event()
  release_post = asyncio.Event()
  original_handle_request = StreamableHTTPServerTransport.handle_request

  async def delayed_existing_session_post(self, scope, receive, send):
    headers = dict(scope.get("headers", []))
    if scope.get("method") == "POST" and b"mcp-session-id" in headers:
      post_entered.set()
      await release_post.wait()
    await original_handle_request(self, scope, receive, send)

  monkeypatch.setattr(
      StreamableHTTPServerTransport,
      "handle_request",
      delayed_existing_session_post,
  )

  async def exercise():
    async with _running_lifespan(app):
      async with httpx.AsyncClient(
          transport=httpx.ASGITransport(app=app),
          base_url="http://multiverse.invalid",
      ) as client:
        async with streamable_http_client(
            "http://multiverse.invalid/mcp",
            http_client=client,
        ) as (read_stream, write_stream, get_session_id):
          async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            headers = {
                "accept": "application/json",
                "mcp-session-id": get_session_id(),
                "mcp-protocol-version": "2025-03-26",
            }
            post_task = asyncio.create_task(
                client.post(
                    "/mcp",
                    headers=headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": "first",
                        "method": "tools/call",
                        "params": {
                            "name": "probe_ping",
                            "arguments": {"value": "first"},
                        },
                    },
                )
            )
            await asyncio.wait_for(post_entered.wait(), timeout=1)
            delete_task = asyncio.create_task(
                client.delete(
                    "/mcp",
                    headers={
                        **headers,
                        "mcp-protocol-version": "2025-03-26",
                    },
                )
            )
            await asyncio.sleep(0)
            assert not delete_task.done()

            release_post.set()
            post = await asyncio.wait_for(post_task, timeout=1)
            delete = await asyncio.wait_for(delete_task, timeout=1)

            assert post.status_code == 200
            assert delete.status_code == 200

  asyncio.run(exercise())


def test_same_session_posts_enter_the_transport_one_at_a_time(
    tmp_path, monkeypatch
):
  """Concurrent POSTs share one FIFO session gate without global blocking."""
  app, _, _ = create_mcp_server(
      _probe_tools(),
      agent_file_root=str(tmp_path),
      gemini_safe_schemas=False,
  )
  first_post_entered = asyncio.Event()
  release_posts = asyncio.Event()
  entries = 0
  original_handle_request = StreamableHTTPServerTransport.handle_request

  async def count_existing_session_posts(self, scope, receive, send):
    nonlocal entries
    headers = dict(scope.get("headers", []))
    if scope.get("method") == "POST" and b"mcp-session-id" in headers:
      entries += 1
      first_post_entered.set()
      await release_posts.wait()
    await original_handle_request(self, scope, receive, send)

  monkeypatch.setattr(
      StreamableHTTPServerTransport,
      "handle_request",
      count_existing_session_posts,
  )

  def request_body(request_id: str, value: str) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": {
            "name": "probe_ping",
            "arguments": {"value": value},
        },
    }

  async def exercise():
    async with _running_lifespan(app):
      async with httpx.AsyncClient(
          transport=httpx.ASGITransport(app=app),
          base_url="http://multiverse.invalid",
      ) as client:
        async with streamable_http_client(
            "http://multiverse.invalid/mcp",
            http_client=client,
        ) as (read_stream, write_stream, get_session_id):
          async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            headers = {
                "accept": "application/json",
                "mcp-session-id": get_session_id(),
                "mcp-protocol-version": "2025-03-26",
            }
            first = asyncio.create_task(
                client.post(
                    "/mcp", headers=headers, json=request_body("1", "one")
                )
            )
            await asyncio.wait_for(first_post_entered.wait(), timeout=1)
            second = asyncio.create_task(
                client.post(
                    "/mcp", headers=headers, json=request_body("2", "two")
                )
            )
            await asyncio.sleep(0)
            assert entries == 1

            release_posts.set()
            assert (await asyncio.wait_for(first, timeout=1)).status_code == 200
            assert (
                await asyncio.wait_for(second, timeout=1)
            ).status_code == 200

  asyncio.run(exercise())


def test_sse_routes_reject_the_wrong_http_methods(tmp_path):
  """A Streamable HTTP probe must not be mistaken for an SSE stream."""
  app, _, _ = create_mcp_server(
      _probe_tools(),
      agent_file_root=str(tmp_path),
      gemini_safe_schemas=False,
  )

  async def exercise():
    async with _running_lifespan(app):
      async with httpx.AsyncClient(
          transport=httpx.ASGITransport(app=app),
          base_url="http://multiverse.invalid",
      ) as client:
        sse = await client.post("/sse", json={"method": "initialize"})
        messages = await client.get("/messages")

    assert sse.status_code == 405
    assert sse.headers["allow"] == "GET"
    assert messages.status_code == 405
    assert messages.headers["allow"] == "POST"

  asyncio.run(exercise())


def test_sse_lists_and_calls_tools(tmp_path):
  """The SSE routes that Hermes and OpenHands use list and call tools."""
  app, _, _ = create_mcp_server(
      _probe_tools(),
      agent_file_root=str(tmp_path),
      gemini_safe_schemas=False,
  )

  async def exercise(base_url):
    async with sse_client(f"{base_url}/sse") as (
        read_stream,
        write_stream,
    ):
      async with ClientSession(read_stream, write_stream) as session:
        await session.initialize()
        listed = await session.list_tools()
        result = await session.call_tool("probe_ping", {"value": "sse"})

        assert [tool.name for tool in listed.tools] == ["probe_ping"]
        assert result.isError is False
        assert result.content[0].text == '{"echo": "sse"}'

  with _running_uvicorn(app) as base_url:
    asyncio.run(exercise(base_url))
