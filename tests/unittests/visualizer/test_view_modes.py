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

"""Playground presentation is independent of the selected dataset/API release."""

from fastapi.testclient import TestClient
import pytest

from visualizer.backend import app as app_module
from visualizer.backend import env_manager
from visualizer.backend import playgrounds
from visualizer.backend import samples
from visualizer.backend import settings
from visualizer.backend import view_modes


def test_desktop_is_default_when_both_bundles_are_available(monkeypatch):
  monkeypatch.setattr(
      settings, "ENVIRONMENTS", {"v1.1.0": {"apis_dir": "/apis"}}
  )
  monkeypatch.setattr(playgrounds, "check_bundle", lambda *args: {})
  config = view_modes.configuration()
  assert config["default_playground_mode"] == "desktop"
  assert all(mode["available"] for mode in config["playground_modes"].values())


def test_tools_remain_available_when_desktop_has_not_been_built(monkeypatch):
  monkeypatch.setattr(
      settings, "ENVIRONMENTS", {"v1.1.0": {"apis_dir": "/apis"}}
  )

  def check(bundle, _apis):
    if bundle.endswith(".desktop-bundle"):
      raise playgrounds.PlaygroundError("not built")
    return {}

  monkeypatch.setattr(playgrounds, "check_bundle", check)
  config = view_modes.configuration()
  assert config["default_playground_mode"] == "tools"
  assert not config["playground_modes"]["desktop"]["available"]
  assert config["playground_modes"]["tools"]["available"]


@pytest.mark.parametrize(
    "mode,expected",
    [
        (None, "/custom/bundle"),
        ("desktop", "/desktop/bundle"),
        ("tools", "/tools/bundle"),
    ],
)
def test_spawn_and_push_select_presentation_without_changing_environment(
    monkeypatch, mode, expected
):
  monkeypatch.setattr(settings, "VIZ_READ_ONLY", False)
  monkeypatch.setattr(
      settings,
      "ENVIRONMENTS",
      {
          "v1.1.0": {
              "apis_dir": "/selected/apis",
              "gui_bundle": "/custom/bundle",
              "desktop_gui_bundle": "/desktop/bundle",
              "tools_gui_bundle": "/tools/bundle",
          }
      },
  )
  monkeypatch.setattr(samples, "load", lambda _: {})
  monkeypatch.setattr(
      env_manager, "result_for", lambda *args: {"initial": {}, "final": {}}
  )
  monkeypatch.setattr(
      env_manager, "cache_key_for", lambda *args: "same-task-state"
  )
  spawned, pushed = [], []
  monkeypatch.setattr(
      playgrounds, "spawn", lambda **kw: spawned.append(kw) or {"id": "viewer"}
  )
  monkeypatch.setattr(
      playgrounds,
      "push_state",
      lambda *args, **kw: pushed.append(kw) or {"ok": True},
  )
  payload = {"sample_id": "task", "environment": "v1.1.0"}
  if mode is not None:
    payload["view_mode"] = mode
  with TestClient(app_module.create_app()) as client:
    assert client.post("/api/playgrounds", json=payload).status_code == 200
    assert (
        client.post("/api/playgrounds/viewer/push", json=payload).status_code
        == 200
    )
    for call in [spawned[0], pushed[0]]:
      assert call["gui_bundle"] == expected
      assert call["apis_dir"] == "/selected/apis"
      assert call["environment"] == "v1.1.0"
      assert call["sample_revision"] == "same-task-state"
    payload["view_mode"] = "../../arbitrary"
    assert client.post("/api/playgrounds", json=payload).status_code == 400
    assert len(spawned) == 1
