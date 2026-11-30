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

"""Serve only the pinned corpus and precomputed snapshots to visitors.

Dataset import and environment preparation are operator-only local commands.
Visitors may start a viewer of an existing snapshot, but cannot upload tasks,
execute initialization, call service tools, or replace database state.
"""

import re

from fastapi import Request
from fastapi.responses import JSONResponse

from . import dataset
from . import env_manager
from . import playgrounds
from . import settings


def install_read_only(app):
  published = dataset.verified_sample_ids()

  def instance_for(instance_id):
    try:
      instance = playgrounds._get(instance_id)
    except playgrounds.PlaygroundError:
      return None
    return instance if instance["sample_id"] in published else None

  async def allowed(request: Request):
    path = request.url.path
    if (
        any(c in path for c in ("%", "\\", "//"))
        or any(ord(c) < 32 for c in path)
        or any(part in {".", ".."} for part in path.split("/"))
    ):
      return False
    reading = request.method in {"GET", "HEAD"}
    if reading:
      if path in {
          "/",
          "/index.html",
          "/favicon.ico",
          "/apple-touch-icon.png",
          "/api/config",
          "/api/samples",
          "/api/playgrounds",
      } or path.startswith("/assets/"):
        return True
      match = re.fullmatch(
          r"/api/samples/([^/]+)(?:/(?:gold_trajectory|env/status|"
          r"env/replay_log|db/(?:initial|final)|db_diff))?",
          path,
      )
      if match:
        return match[1] in published
    if request.method == "POST" and path == "/api/playgrounds":
      try:
        raw = await request.body()
        if len(raw) > 4096:
          return False
        body = await request.json()
        if (
            not isinstance(body, dict)
            or set(body) - {"sample_id", "variant", "environment", "view_mode"}
            or not isinstance(body.get("sample_id"), str)
            or body["sample_id"] not in published
            or body.get("variant", "initial") not in {"initial", "final"}
            or body.get("view_mode") not in (None, "desktop", "tools")
        ):
          return False
        _, env = settings.get_environment(body.get("environment"))
        cached = env_manager.result_for(body["sample_id"], env["apis_dir"])
        return bool(
            cached
            and not cached.get("error")
            and isinstance(cached.get("initial"), dict)
            and isinstance(cached.get("final"), dict)
        )
      except (KeyError, ValueError, TypeError, RuntimeError, OSError):
        return False
    heartbeat = re.fullmatch(r"/api/playgrounds/([^/]+)/heartbeat", path)
    if heartbeat and request.method == "POST":
      return instance_for(heartbeat[1]) is not None
    proxy = re.fullmatch(r"/pg/([^/]+)/(.*)", path)
    if not reading or not proxy or not (instance := instance_for(proxy[1])):
      return False
    child = proxy[2]
    if child in {
        "",
        "index.html",
        "favicon.ico",
        "apple-touch-icon.png",
        "health",
        "api/time",
        "api/config",
        "api/services",
    } or child.startswith(("assets/", "icons/")):
      return True
    service = re.fullmatch(r"api/services/([^/]+)(?:/(state|tools))?", child)
    return bool(service and service[1] in instance["services"])

  @app.middleware("http")
  async def enforce_read_only(request: Request, call_next):
    origin = request.headers.get("origin")
    expected = f"{request.url.scheme}://{request.headers.get('host', '')}"
    if (
        request.method not in {"GET", "HEAD"} and origin and origin != expected
    ) or not await allowed(request):
      response = JSONResponse(
          {"detail": "This dataset viewer is read-only."}, status_code=403
      )
    elif re.fullmatch(r"/pg/[^/]+/api/config", request.url.path):
      response = JSONResponse(
          {"read_only": True, "mutation_warning_enabled": False}
      )
    else:
      response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response

  return published
