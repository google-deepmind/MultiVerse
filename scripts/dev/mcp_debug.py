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

"""Test MCP server connectivity and tool calls.

Usage:
    # Start the harness server first:
    multiverse harness_serve <sample_id> --port 7018 --mcp_port 7019

    # Then run this test:
    python -m scripts.dev.mcp_debug                            # default: localhost:7019
    python -m scripts.dev.mcp_debug http://localhost:7019/sse  # explicit URL
    python -m scripts.dev.mcp_debug http://localhost:7019/sse 7018
"""

import asyncio
import json
import sys

import requests


async def test_mcp(mcp_url: str, rest_port: int = 7018):
  from mcp import ClientSession
  from mcp.client.sse import sse_client

  print(f"Connecting to MCP server at {mcp_url}...")
  async with sse_client(mcp_url) as (read, write):
    async with ClientSession(read, write) as session:
      print("Initializing session...")
      await session.initialize()
      print("Session initialized.\n")

      # List tools
      tools_result = await session.list_tools()
      tools = tools_result.tools
      print(f"MCP tools: {len(tools)}")
      for t in tools[:5]:
        desc = (t.description or "")[:60]
        print(f"  {t.name}: {desc}")
      if len(tools) > 5:
        print(f"  ... ({len(tools)} total)")

      # Call a tool
      print("\n--- Calling contacts_list_contacts via MCP ---")
      result = await session.call_tool("contacts_list_contacts", {})
      for content in result.content:
        parsed = json.loads(content.text)
        contacts = parsed.get("contacts", [])
        print(f"Contacts returned: {len(contacts)}")
        if contacts:
          n = contacts[0].get("names", [{}])[0]
          print(
              f"  First: {n.get('givenName', '?')} {n.get('familyName', '?')}"
          )

      print("\nMCP test passed.")

  # Verify call log captured the MCP call (via REST control endpoint)
  print(f"\n--- Verifying call log (REST :{ rest_port}) ---")
  log = requests.get(f"http://localhost:{rest_port}/_control/call_log").json()
  print(f"Calls logged: {log['count']}")
  for c in log["calls"]:
    print(f"  {c['tool_name']}({json.dumps(c['args'])})")


if __name__ == "__main__":
  mcp_url = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:7019/sse"
  rest_port = int(sys.argv[2]) if len(sys.argv) > 2 else 7018
  asyncio.run(test_mcp(mcp_url, rest_port))
