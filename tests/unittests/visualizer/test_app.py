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

"""Tests for visualizer.backend.app."""

import pytest

from visualizer.backend import app as app_module


def test_visualizer_has_no_login_gate(monkeypatch):
  monkeypatch.setattr(app_module.settings, "ENVIRONMENTS", {})
  app = app_module.create_app()

  assert all(route.path != "/auth/login" for route in app.routes)
  assert all(
      middleware.kwargs.get("dispatch").__name__ != "require_auth"
      for middleware in app.user_middleware
      if middleware.kwargs.get("dispatch")
  )
  config_route = next(
      route for route in app.routes if route.path == "/api/config"
  )
  assert config_route.endpoint() == {"environments": {}}


def test_playground_proxy_accepts_state_update_method(monkeypatch):
  monkeypatch.setattr(app_module.settings, "VIZ_HOST", "127.0.0.1")
  app = app_module.create_app()

  route = next(route for route in app.routes if route.path.startswith("/pg/"))
  assert "PUT" in route.methods


def test_playground_host_must_remain_private(monkeypatch):
  monkeypatch.setattr(app_module.settings, "VIZ_GUI_HOST", "0.0.0.0")

  with pytest.raises(RuntimeError, match="VIZ_GUI_HOST"):
    app_module.create_app()


def test_spa_route_cannot_read_outside_frontend(tmp_path, monkeypatch):
  visualizer = tmp_path / "visualizer"
  dist = visualizer / "frontend" / "dist"
  (dist / "assets").mkdir(parents=True)
  (dist / "index.html").write_text("ok")
  (visualizer / "secret.txt").write_text("do not serve")
  monkeypatch.setattr(app_module.settings, "VISUALIZER_ROOT", visualizer)
  app = app_module.create_app()
  route = next(route for route in app.routes if route.path == "/{path:path}")

  with pytest.raises(app_module.HTTPException) as exc:
    route.endpoint("../../secret.txt")

  assert exc.value.status_code == 404


def test_default_api_directory_matches_default_bundle():
  import json
  from pathlib import Path

  root = Path(app_module.settings._default_apis_dir("v1.1.0"))
  assert (
      json.loads((root / ".multiverse-runtime.json").read_text())["api_version"]
      == "v1.1.0"
  )
