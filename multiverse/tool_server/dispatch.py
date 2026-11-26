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

"""Agent-facing REST and MCP execution for MultiVerse tools."""

from collections import deque
from contextlib import asynccontextmanager
import json
import logging
from typing import Any
from typing import Dict
from typing import List
from typing import Tuple

import anyio
from fastapi import Body
from fastapi import FastAPI
from fastapi import Request
import jsonschema

from multiverse.exceptions import connector_failure_outcome_from_exception
from multiverse.exceptions import EvaluationDispositionError
from multiverse.exceptions import UnscoredExecutionError
from multiverse.tool_server.filesystem import cleanup_brokered_files
from multiverse.tool_server.filesystem import materialize_route_filesystem_result
from multiverse.tool_server.filesystem import prepare_route_filesystem_arguments
from multiverse.tool_server.filesystem import restore_persisted_filesystem_arguments
from multiverse.tool_server.serving import json_schema_to_pydantic
from multiverse.tool_server.serving import params_to_kwargs
from multiverse.tool_server.serving import tool_error_text
from multiverse.tool_server.surface import dedupe_nullable_anyof
from multiverse.tool_server.surface import jsonschema_execution_schema
from multiverse.tool_server.surface import mcp_input_schema
from multiverse.tool_server.trust import log_call
from multiverse.tool_server.trust import openclaw_request_evidence
from multiverse.tool_server.trust import snapshot
from multiverse.tool_server.trust import ToolCallAdmission
from multiverse.utils.exception_log import log_exception

logger = logging.getLogger("harness_server")

_OPAQUE_UNSCORED_TOOL_ERROR = (
    "Tool execution ended without a scoreable result. The evaluation will"
    " retry."
)


class _McpSessionRequestGate:
  """FIFO serialization for state-changing requests in one MCP session.

  Streamable HTTP permits requests for one session to arrive on separate HTTP
  connections. The pinned MCP manager does not order an existing session's
  POST and DELETE requests, so DELETE could otherwise close streams beneath an
  earlier POST.
  """

  def __init__(self) -> None:
    self._condition = anyio.Condition()
    self._queues: dict[str, deque[object]] = {}

  @asynccontextmanager
  async def hold(self, session_id: str):
    """Hold the session's FIFO turn, removing canceled waiters safely."""
    token = object()
    acquired = False
    async with self._condition:
      queue = self._queues.setdefault(session_id, deque())
      queue.append(token)
      try:
        while queue[0] is not token:
          await self._condition.wait()
        acquired = True
      except BaseException:
        queue.remove(token)
        if not queue:
          del self._queues[session_id]
        self._condition.notify_all()
        raise

    try:
      yield
    finally:
      if acquired:
        # A canceled handler still has to advance the queue. Shield this small
        # transition so cancellation cannot strand later same-session work.
        with anyio.CancelScope(shield=True):
          async with self._condition:
            queue = self._queues[session_id]
            assert queue[0] is token
            queue.popleft()
            if not queue:
              del self._queues[session_id]
            self._condition.notify_all()


def _mcp_session_id_from_scope(scope: dict) -> str | None:
  """Read a nonempty MCP session ID from an ASGI HTTP scope."""
  for name, value in scope.get("headers", ()):  # ASGI supplies byte pairs.
    if name.lower() == b"mcp-session-id" and value:
      return value.decode("latin-1")
  return None


def _dispatch_error_outcome(
    error: BaseException,
    *,
    stage: str,
    tool_name: str,
    connector: object = None,
) -> tuple[BaseException, dict | None, dict | None, bool]:
  """Classify one route failure without granting local code provider authority."""
  outcome: BaseException = error
  if not isinstance(
      error, (EvaluationDispositionError, UnscoredExecutionError)
  ):
    if stage == "connector_call":
      translated = connector_failure_outcome_from_exception(
          error, tool_name=tool_name, connector=connector
      )
      if translated is not None:
        outcome = translated
    elif not (
        stage == "preparation"
        and isinstance(error, (AttributeError, KeyError, TypeError, ValueError))
    ):
      outcome = UnscoredExecutionError(
          error_kind=f"tool_{stage}_failed",
          phase="tool_call",
          detail=f"local {stage} failed for {tool_name}",
      )

  if isinstance(outcome, EvaluationDispositionError):
    return outcome, outcome.disposition_record(), None, True
  if isinstance(outcome, UnscoredExecutionError):
    return outcome, None, outcome.unresolved_failure_record(), True
  return outcome, None, None, False


def _log_dispatch_error(
    *,
    reported_error: BaseException,
    source_error: BaseException,
    tool_name: str,
    toolset: str,
    function: str,
    stage: str,
    arguments: dict,
) -> None:
  """Log one translated dispatch failure and its bounded source cause."""
  log_exception(
      reported_error,
      "tool_call",
      {"tool_name": tool_name, "toolset": toolset, "function": function},
  )
  if reported_error is source_error:
    return
  # The translated outcome (for example tool_connector_internal) deliberately
  # hides provider prose from the model. Keep the source exception in operator
  # logs with metadata names only, never argument values.
  log_exception(
      source_error,
      "tool_call_connector_cause",
      {
          "tool_name": tool_name,
          "toolset": toolset,
          "function": function,
          "stage": stage,
          "translated_to": getattr(
              reported_error,
              "error_kind",
              type(reported_error).__name__,
          ),
          "argument_names": sorted(str(key) for key in arguments)[:32],
      },
  )


def _restore_and_cleanup_route_files(
    *, route: str, func, arguments: dict, semantic_arguments: dict, paths: list
) -> None:
  try:
    restore_persisted_filesystem_arguments(
        route, func, arguments, semantic_arguments
    )
  finally:
    cleanup_brokered_files(paths)


def register_rest_tool_endpoints(
    app: FastAPI,
    toolset: str,
    tools: Dict[str, Any],
    *,
    harness_type: str,
    agent_file_root: str,
    tool_call_admission: ToolCallAdmission | None = None,
) -> None:
  """Register executable REST endpoints for one MultiVerse toolset."""
  tool_call_admission = tool_call_admission or ToolCallAdmission(
      enabled=harness_type == "openclaw"
  )
  for tool_name, tool_info in tools.items():
    func = tool_info["func"]
    spec = tool_info["spec"]
    endpoint_name = tool_name
    description = spec.get("description", func.__doc__ or "")
    parameters_schema = spec.get("parameters", {})

    InputModel = json_schema_to_pydantic(
        f"{toolset}_{endpoint_name}_Input", parameters_schema
    )

    def make_handler(ts, ename, fn, full_name):
      async def handler(request: Request, params: InputModel = Body(...)):
        gate_evidence = openclaw_request_evidence(
            request, harness_type=harness_type
        )
        admitted_call_id = tool_call_admission.begin(gate_evidence)
        brokered_paths = []
        logged_kwargs = {}
        kwargs = {}
        route = f"/{ts}/{ename}"
        cleanup_complete = False
        stage = "preparation"
        try:
          kwargs = params_to_kwargs(params)
          logged_kwargs = snapshot(kwargs)
          logged_kwargs, brokered_paths = prepare_route_filesystem_arguments(
              route, kwargs, agent_file_root
          )
          stage = "connector_call"
          result = fn(**kwargs)
          stage = "cleanup"
          _restore_and_cleanup_route_files(
              route=route,
              func=fn,
              arguments=kwargs,
              semantic_arguments=logged_kwargs,
              paths=brokered_paths,
          )
          cleanup_complete = True
          stage = "postprocessing"
          result = materialize_route_filesystem_result(
              route, result, agent_file_root
          )
          log_call(
              tool_name=full_name,
              toolset=ts,
              function=ename,
              args=logged_kwargs,
              result=result,
              status="success",
              gate_evidence=gate_evidence,
          )
          return {"status": "success", "result": result}
        except Exception as error:
          if not cleanup_complete:
            try:
              _restore_and_cleanup_route_files(
                  route=route,
                  func=fn,
                  arguments=kwargs,
                  semantic_arguments=logged_kwargs,
                  paths=brokered_paths,
              )
            except Exception as cleanup_error:
              error = cleanup_error
              stage = "cleanup"
            cleanup_complete = True
          (
              reported_error,
              failure_disposition,
              unresolved_failure,
              opaque,
          ) = _dispatch_error_outcome(
              error, stage=stage, tool_name=full_name, connector=fn
          )
          _log_dispatch_error(
              reported_error=reported_error,
              source_error=error,
              tool_name=full_name,
              toolset=ts,
              function=ename,
              stage=stage,
              arguments=kwargs,
          )
          public_error = (
              _OPAQUE_UNSCORED_TOOL_ERROR if opaque else str(reported_error)
          )
          log_call(
              tool_name=full_name,
              toolset=ts,
              function=ename,
              args=logged_kwargs,
              result=None,
              status="error",
              error=public_error,
              gate_evidence=gate_evidence,
              failure_disposition=failure_disposition,
              unresolved_failure=unresolved_failure,
          )
          response = {
              "status": "error",
              "result": (
                  _OPAQUE_UNSCORED_TOOL_ERROR
                  if opaque
                  else tool_error_text(reported_error)
              ),
          }
          return response
        finally:
          tool_call_admission.complete(admitted_call_id)

      return handler

    full_tool_name = f"{toolset}_{endpoint_name}"
    handler = make_handler(toolset, endpoint_name, func, full_tool_name)
    app.post(
        f"/{toolset}/{endpoint_name}",
        tags=[toolset],
        summary=description.split("\n")[0] if description else endpoint_name,
        description=description,
    )(handler)
    logger.info("Registered endpoint: POST /%s/%s", toolset, endpoint_name)


def create_mcp_server(
    all_tools: Dict[str, Dict[str, Any]],
    *,
    agent_file_root: str,
    gemini_safe_schemas: bool,
    host: str = "0.0.0.0",
    port: int = 9000,
):
  """Create the executable Streamable HTTP and SSE MCP surfaces."""
  from mcp.server import Server
  from mcp.server.sse import SseServerTransport
  from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
  from mcp.types import CallToolResult
  from mcp.types import TextContent
  from mcp.types import Tool as MCPTool
  from pydantic import BaseModel

  server = Server("multiverse")
  tool_registry: Dict[str, Tuple] = {}
  mcp_tool_list: List[MCPTool] = []

  for toolset, tools in all_tools.items():
    for tool_name, tool_info in tools.items():
      func = tool_info["func"]
      spec = tool_info["spec"]
      endpoint_name = tool_name
      full_name = f"{toolset}_{endpoint_name}"
      input_model = json_schema_to_pydantic(
          f"{full_name}_Input", spec.get("parameters", {})
      )
      execution_schema = jsonschema_execution_schema(spec.get("parameters", {}))
      route = f"/{toolset}/{endpoint_name}"
      tool_registry[full_name] = (
          func,
          toolset,
          endpoint_name,
          input_model,
          execution_schema,
          route,
      )
      advertised_schema = dedupe_nullable_anyof(
          spec.get("parameters", {"type": "object", "properties": {}})
      )
      mcp_tool_list.append(
          MCPTool(
              name=full_name,
              description=spec.get("description", "") or "",
              inputSchema=mcp_input_schema(
                  advertised_schema,
                  gemini_safe=gemini_safe_schemas,
              ),
          )
      )

  @server.list_tools()
  async def list_tools():
    return mcp_tool_list

  # Gemini's provider-facing schema uses the OpenAPI ``nullable`` keyword,
  # which Gemini accepts but jsonschema (used by the MCP SDK here) ignores.
  # The Gemini path therefore validates inside the handler against a separate,
  # standards-valid execution schema.  Other providers retain the SDK's
  # ordinary validator unchanged.
  @server.call_tool(validate_input=not gemini_safe_schemas)
  async def call_tool(name: str, arguments: dict) -> list | CallToolResult:
    if name not in tool_registry:
      return [
          TextContent(
              type="text", text=json.dumps({"error": f"Unknown tool: {name}"})
          )
      ]

    (
        func,
        toolset,
        endpoint_name,
        input_model,
        execution_schema,
        route,
    ) = tool_registry[name]
    if gemini_safe_schemas:
      try:
        jsonschema.validate(instance=arguments, schema=execution_schema)
      except jsonschema.ValidationError as error:
        return CallToolResult(
            content=[
                TextContent(
                    type="text",
                    text=f"Input validation error: {error.message}",
                )
            ],
            isError=True,
        )
    brokered_paths = []
    logged_arguments = {}
    semantic_arguments = {}
    cleanup_complete = False
    stage = "preparation"
    try:
      request_arguments = snapshot(arguments)
      if isinstance(input_model, type) and issubclass(input_model, BaseModel):
        arguments = params_to_kwargs(input_model(**arguments))
      logged_arguments = snapshot(arguments)
      semantic_arguments, brokered_paths = prepare_route_filesystem_arguments(
          route, arguments, agent_file_root
      )
      logged_arguments = semantic_arguments
      stage = "connector_call"
      result = func(**arguments)
      stage = "cleanup"
      _restore_and_cleanup_route_files(
          route=route,
          func=func,
          arguments=arguments,
          semantic_arguments=semantic_arguments,
          paths=brokered_paths,
      )
      cleanup_complete = True
      stage = "postprocessing"
      result = materialize_route_filesystem_result(
          route, result, agent_file_root
      )
      log_call(
          tool_name=name,
          toolset=toolset,
          function=endpoint_name,
          args=logged_arguments,
          result=result,
          status="success",
          request_args=request_arguments,
      )
      return [TextContent(type="text", text=json.dumps(result, default=str))]
    except Exception as error:
      if not cleanup_complete:
        try:
          _restore_and_cleanup_route_files(
              route=route,
              func=func,
              arguments=arguments,
              semantic_arguments=semantic_arguments,
              paths=brokered_paths,
          )
        except Exception as cleanup_error:
          error = cleanup_error
          stage = "cleanup"
        cleanup_complete = True
      reported_error, failure_disposition, unresolved_failure, opaque = (
          _dispatch_error_outcome(
              error, stage=stage, tool_name=name, connector=func
          )
      )
      _log_dispatch_error(
          reported_error=reported_error,
          source_error=error,
          tool_name=name,
          toolset=toolset,
          function=endpoint_name,
          stage=stage,
          arguments=arguments,
      )
      public_error = (
          _OPAQUE_UNSCORED_TOOL_ERROR if opaque else str(reported_error)
      )
      log_call(
          tool_name=name,
          toolset=toolset,
          function=endpoint_name,
          args=logged_arguments,
          result=None,
          status="error",
          error=public_error,
          request_args=request_arguments,
          failure_disposition=failure_disposition,
          unresolved_failure=unresolved_failure,
      )
      return [
          TextContent(
              type="text",
              text=json.dumps(
                  _OPAQUE_UNSCORED_TOOL_ERROR
                  if opaque
                  else tool_error_text(reported_error),
                  default=str,
              ),
          )
      ]

  logger.info("MCP server created with %s tools", len(tool_registry))
  sse = SseServerTransport("/messages")
  # OpenCode's pinned SSE client uses EventSource's transparent reconnect.
  # A reconnect establishes a fresh SSE transport session, but the client then
  # sends tools/call without repeating MCP initialization; the fresh
  # ServerSession rejects every later call with -32602.  Streamable HTTP keeps
  # the MCP session ID independent of any one HTTP connection, so use it for
  # clients that support Streamable HTTP and serve SSE for Hermes and
  # OpenHands.
  streamable_http = StreamableHTTPSessionManager(
      server,
      json_response=True,
  )
  session_request_gate = _McpSessionRequestGate()

  async def handle_sse_connection(scope, receive, send):
    async with sse.connect_sse(scope, receive, send) as (
        read_stream,
        write_stream,
    ):
      await server.run(
          read_stream, write_stream, server.create_initialization_options()
      )

  async def handle_lifespan(receive, send):
    """Run the Streamable HTTP session manager for the ASGI app lifetime."""
    startup_complete = False
    try:
      async with streamable_http.run():
        while True:
          message = await receive()
          if message["type"] == "lifespan.startup":
            await send({"type": "lifespan.startup.complete"})
            startup_complete = True
          elif message["type"] == "lifespan.shutdown":
            break
      await send({"type": "lifespan.shutdown.complete"})
    except BaseException as error:
      logger.exception("MCP ASGI lifespan failed")
      if startup_complete:
        await send({
            "type": "lifespan.shutdown.failed",
            "message": str(error),
        })
      else:
        await send({
            "type": "lifespan.startup.failed",
            "message": str(error),
        })
      raise

  async def send_method_not_allowed(send, allowed_method: str):
    await send({
        "type": "http.response.start",
        "status": 405,
        "headers": [(b"allow", allowed_method.encode("ascii"))],
    })
    await send({"type": "http.response.body", "body": b"Method Not Allowed"})

  async def mcp_asgi_app(scope, receive, send):
    if scope.get("type") == "lifespan":
      await handle_lifespan(receive, send)
      return
    if scope.get("type") != "http":
      return
    path = scope.get("path", "")
    method = scope.get("method", "GET").upper()
    if path in {"/mcp", "/mcp/"}:
      session_id = _mcp_session_id_from_scope(scope)
      if session_id is not None and method in {"POST", "DELETE"}:
        async with session_request_gate.hold(session_id):
          await streamable_http.handle_request(scope, receive, send)
      else:
        # GET/SSE can remain long-lived and does not mutate session state.
        await streamable_http.handle_request(scope, receive, send)
    elif path in {"/sse", "/sse/"} and method == "GET":
      await handle_sse_connection(scope, receive, send)
    elif path in {"/messages", "/messages/"} and method == "POST":
      await sse.handle_post_message(scope, receive, send)
    elif path in {"/sse", "/sse/"}:
      await send_method_not_allowed(send, "GET")
    elif path in {"/messages", "/messages/"}:
      await send_method_not_allowed(send, "POST")
    else:
      await send({"type": "http.response.start", "status": 404, "headers": []})
      await send({"type": "http.response.body", "body": b"Not Found"})

  return mcp_asgi_app, host, port
