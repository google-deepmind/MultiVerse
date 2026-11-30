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

"""Evaluator-only MultiVerse database and assertion control routes.

This dependency-light module is vendored into the harness image.  It owns the
control-token boundary, database snapshots, health probe, and final assertion
execution.  Agent-facing tool dispatch and trusted call evidence live in
separate modules.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import logging
import re
import traceback
from typing import Any
from typing import Dict
from typing import List

from fastapi import Body
from fastapi import FastAPI
from fastapi import HTTPException
from starlette.responses import JSONResponse

from multiverse.exceptions import EvaluationDispositionError
from multiverse.exceptions import provider_infra_disposition_from_exception
from multiverse.exceptions import provider_unresolved_failure_from_exception
from multiverse.exceptions import UnresolvedFailure
from multiverse.exceptions import UnscoredExecutionError
from multiverse.tool_server.infra import classify_infra_exception
from multiverse.tool_server.infra import has_provider_exception
from multiverse.tool_server.infra import http_status_from_exception

logger = logging.getLogger("harness_server")

_ASSERTION_EXECUTION_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def _assertion_code_digest(code_blocks: List[Any]) -> str:
  """Bind one opaque execution ID to one exact assertion program."""
  canonical = json.dumps(
      code_blocks,
      ensure_ascii=False,
      separators=(",", ":"),
      sort_keys=True,
  ).encode("utf-8")
  return hashlib.sha256(canonical).hexdigest()


def _execute_assertion_code_blocks(code_blocks: List[Any]) -> Dict[str, Any]:
  """Execute final assertions once and return the control-plane verdict."""
  env: Dict[str, Any] = {
      "__builtins__": __builtins__,
      "__name__": "__main__",
  }
  for index, code in enumerate(code_blocks):
    cell_num = index + 1
    logger.info("Executing 'Final Assertion' cell no %s", cell_num)
    try:
      exec(code, env, env)
    except (Exception, SystemExit) as error:
      failing_line = None
      tb = traceback.extract_tb(error.__traceback__)
      for frame in reversed(tb):
        if frame.filename == "<string>":
          failing_line = frame.lineno
          break
      failure_disposition = None
      unresolved_failure = None
      if isinstance(error, EvaluationDispositionError):
        failure_disposition = {
            **error.disposition_record(),
            "phase": "assertion",
        }
      elif isinstance(error, UnscoredExecutionError):
        unresolved_failure = error.unresolved_failure_record(
            include_detail=True
        )
      else:
        if has_provider_exception(error):
          failure_disposition = provider_infra_disposition_from_exception(error)
          if failure_disposition is not None:
            failure_disposition = {
                **failure_disposition,
                "phase": "assertion",
            }
          else:
            unresolved_failure = provider_unresolved_failure_from_exception(
                error,
                error_kind="assertion_provider_unclassified",
                phase="assertion",
            )
            unresolved_failure["detail"] = (
                f"final assertion cell {cell_num} raised an unclassified"
                " provider exception"
            )
        elif classify_infra_exception(error) is not None:
          failure_disposition = {
              "disposition": "transient_infra",
              "error_kind": "assertion_transport",
              "phase": "assertion",
          }
        elif http_status_from_exception(error) in {401, 403}:
          unresolved_failure = UnresolvedFailure(
              error_kind="assertion_http_status_unclassified",
              phase="assertion",
              detail=(
                  f"final assertion cell {cell_num} raised an ambiguous HTTP"
                  " authentication status"
              ),
          ).to_record()
      if failure_disposition is not None:
        logger.warning(
            "Final assertion cell %s hit infrastructure (%s)",
            cell_num,
            failure_disposition["error_kind"],
        )
        return {
            "success": None,
            "error_kind": "infra",
            "message": "final assertion hit infrastructure",
            "failing_line": failing_line,
            "failure_disposition": failure_disposition,
        }
      if unresolved_failure is not None:
        logger.warning(
            "Final assertion cell %s hit an unclassified provider failure",
            cell_num,
        )
        return {
            "success": None,
            "error_kind": "unresolved",
            "message": "final assertion hit an unclassified provider failure",
            "failing_line": failing_line,
            "unresolved_failure": unresolved_failure,
        }
      message = str(error)
      if not isinstance(error, AssertionError):
        message = f"{type(error).__name__}: {message}"
        if failing_line is not None:
          message += f" (line {failing_line})"
      logger.warning(
          "Final assertion cell %s failed: %s (line %s)",
          cell_num,
          error,
          failing_line,
      )
      return {
          "success": False,
          "error_kind": "assertion",
          "message": message,
          "failing_line": failing_line,
      }

  logger.info("Final assertions passed")
  return {
      "success": True,
      "error_kind": "assertion",
      "message": "success",
      "failing_line": None,
  }


def install_control_token_auth(app: FastAPI, token: str | None) -> None:
  """Require the control token on every evaluator route except health."""
  if not token:
    return

  @app.middleware("http")
  async def _require_control_token(request, call_next):
    if request.url.path != "/_control/health":
      if request.headers.get("x-control-token") != token:
        return JSONResponse(
            status_code=401,
            content={"detail": "missing or invalid X-Control-Token"},
        )
    return await call_next(request)


def register_db_state_endpoints(app: FastAPI, modules: List[str]) -> None:
  """Register evaluator DB snapshots using in-process minification semantics."""
  for mod_name in modules:
    try:
      db_module = importlib.import_module(f"{mod_name}.SimulationEngine.db")
      if hasattr(db_module, "DB"):

        def make_db_handler(mod, module_name):
          async def handler():
            get_min = getattr(mod, "get_minified_state", None)
            if callable(get_min):
              try:
                return get_min()
              except Exception as error:
                logger.error(
                    "get_minified_state failed for %s: %s", mod.__name__, error
                )
                raise HTTPException(
                    status_code=503,
                    detail=(
                        "transient_infra (db_state): minification failed for"
                        f" {module_name}: {error}"
                    ),
                ) from error
            return mod.DB

          return handler

        app.get(
            f"/{mod_name}/_db_state",
            tags=[mod_name],
            summary=f"View current state of {mod_name} database",
        )(make_db_handler(db_module, mod_name))
        logger.info("Registered DB state endpoint: GET /%s/_db_state", mod_name)
    except (ImportError, AttributeError):
      pass


def register_evaluator_control_endpoints(app: FastAPI) -> None:
  """Register health and final-assertion routes for the evaluator."""

  # One control app belongs to one sample and is served by one uvicorn worker.
  # Assertion execution is synchronous on that worker, so another request
  # cannot enter this handler until the first execution has completed and its
  # verdict has been cached. This makes a retry after an ambiguous client read
  # timeout return the original verdict instead of executing state-observing
  # (and occasionally stateful) verifier code twice.
  assertion_results: Dict[str, tuple[str, Dict[str, Any]]] = {}

  @app.get("/_control/health", tags=["control"])
  async def health():
    return {"status": "ok", "tools_served": True}

  @app.post("/_control/run_assertions", tags=["control"])
  async def run_assertions(payload: Dict[str, Any] = Body(...)):
    code_blocks = payload.get("code_blocks", [])
    if isinstance(code_blocks, str):
      code_blocks = [code_blocks]
    execution_id = payload.get("assertion_execution_id")
    if execution_id is not None and (
        not isinstance(execution_id, str)
        or not _ASSERTION_EXECUTION_ID_RE.fullmatch(execution_id)
    ):
      raise HTTPException(
          status_code=422,
          detail="assertion_execution_id must be 32 lowercase hex characters",
      )

    code_digest = None
    if execution_id is not None:
      code_digest = _assertion_code_digest(code_blocks)
      cached = assertion_results.get(execution_id)
      if cached is not None:
        cached_digest, cached_result = cached
        if cached_digest != code_digest:
          raise HTTPException(
              status_code=409,
              detail=(
                  "assertion_execution_id was reused for different code_blocks"
              ),
          )
        logger.info(
            "Returning cached final-assertion verdict for execution %s",
            execution_id,
        )
        return cached_result

    result = _execute_assertion_code_blocks(code_blocks)
    if execution_id is not None:
      result["assertion_execution_id"] = execution_id
      assertion_results[execution_id] = (code_digest, result)
    return result
