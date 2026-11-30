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

"""Tests for visualizer.backend.playgrounds."""

import json
from pathlib import Path
import threading
import time

import pytest

from visualizer.backend import playgrounds


class _Process:

  def poll(self):
    return None


class _ExitedProcess:

  def poll(self):
    return 1


class _Response:
  status = 200
  payload = b'{"ok": true}'
  location = None

  def read(self):
    return self.payload

  def getheader(self, name):
    return self.location if name.lower() == "location" else None

  def getheaders(self):
    return [("Content-Type", "application/json"), ("Connection", "close")]


class _Connection:
  calls = []

  def __init__(self, *_args, **_kwargs):
    pass

  def request(self, method, path, body=None, headers=None):
    self.calls.append((method, path, body, headers))

  def getresponse(self):
    return _Response()

  def close(self):
    pass


def _api_dir(tmp_path: Path, version: str, services=("clock",)) -> Path:
  root = tmp_path / "api_runtime"
  root.mkdir()
  (root / "manifest.json").write_text(
      json.dumps({
          "api_version": version.removesuffix(".debranded"),
          "debranded": version.endswith(".debranded"),
      })
  )
  for name in services:
    package = root / "APIs" / name
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
  return root


def _bundle(tmp_path: Path, version: str, services=("clock",)) -> Path:
  root = tmp_path / "bundle"
  (root / "gui" / "backend").mkdir(parents=True)
  (root / "gui" / "backend" / "run.py").write_text("")
  (root / "gui" / "backend" / "server.py").write_text("")
  assets = root / "gui" / "frontend" / "dist" / "assets"
  assets.mkdir(parents=True)
  (assets.parent / "index.html").write_text("")
  (root / "bundle_manifest.json").write_text(
      json.dumps({
          "flavor": "test",
          "apis_version": version,
          "services": list(services),
      })
  )
  return root


def _instance(tmp_path: Path) -> dict:
  return {
      "id": "pg-1",
      "key": (
          "sample",
          "revision-1",
          "initial",
          "default",
          "/apis",
          "/bundle",
      ),
      "sample_id": "sample",
      "sample_revision": "revision-1",
      "variant": "initial",
      "environment": "default",
      "apis_dir": "/apis",
      "gui_bundle": "/bundle",
      "port": 12345,
      "auth_token": "private-token",
      "proc": _Process(),
      "root": tmp_path,
      "services": ["clock"],
      "started_at": 1.0,
      "last_seen": 1.0,
  }


@pytest.mark.parametrize("version", ["v1.0.0", "v1.1.0"])
def test_committed_bundle_and_launchers_match_current_apis(version):
  visualizer_root = playgrounds.settings.VISUALIZER_ROOT
  api_dir = Path(playgrounds.settings._default_apis_dir(version))
  bundle = visualizer_root / "bundles" / "default"

  manifest = playgrounds.check_bundle(str(bundle), str(api_dir))

  assert manifest["apis_version"] == version
  assert (
      "MULTIVERSE_API_VERSION" in (
          visualizer_root / "scripts" / "run.sh"
      ).read_text()
  )
  dockerfile = (visualizer_root / "Dockerfile").read_text()
  assert "COPY api_runtime /app/api_runtime" in dockerfile
  assert (
      "!api_runtime" in (
          visualizer_root / "Dockerfile.dockerignore"
      ).read_text().splitlines()
  )


def test_canonical_runtime_requires_a_valid_manifest(tmp_path):
  api_dir = _api_dir(tmp_path, "1")
  bundle = _bundle(tmp_path, "1")
  manifest = api_dir / "manifest.json"
  manifest.write_text('{"api_version": "1"}')
  with pytest.raises(
      playgrounds.PlaygroundError, match="Invalid API runtime manifest"
  ):
    playgrounds.check_bundle(str(bundle), str(api_dir))
  manifest.unlink()
  with pytest.raises(playgrounds.PlaygroundError, match="manifest is missing"):
    playgrounds.check_bundle(str(bundle), str(api_dir))


@pytest.mark.parametrize("version", ["v1.0.0", "v1.1.0"])
def test_public_api_version_rejects_branded_runtime_manifest(tmp_path, version):
  api_dir = _api_dir(tmp_path, version)
  bundle = _bundle(tmp_path, version)
  with pytest.raises(playgrounds.PlaygroundError, match="debranded services"):
    playgrounds.check_bundle(str(bundle), str(api_dir))


def test_bundle_must_match_api_version(tmp_path):
  api_dir = _api_dir(tmp_path, "2")
  bundle = _bundle(tmp_path, "1")

  with pytest.raises(playgrounds.PlaygroundError, match="version mismatch"):
    playgrounds.check_bundle(str(bundle), str(api_dir))


def test_bundle_services_must_exist_in_selected_apis(tmp_path):
  api_dir = _api_dir(tmp_path, "1")
  bundle = _bundle(tmp_path, "1", services=("clock", "mail"))

  with pytest.raises(playgrounds.PlaygroundError, match="mail"):
    playgrounds.check_bundle(str(bundle), str(api_dir))


def test_port_reservations_are_unique(monkeypatch):
  playgrounds._reserved_ports.clear()
  monkeypatch.setattr(playgrounds.settings, "PLAYGROUND_PORT_MIN", 19100)
  monkeypatch.setattr(playgrounds.settings, "PLAYGROUND_PORT_MAX", 19103)
  monkeypatch.setattr(playgrounds, "_port_is_available", lambda _port: True)

  first = playgrounds._reserve_port()
  second = playgrounds._reserve_port()
  assert (first, second) == (19100, 19101)

  playgrounds._release_port(first)
  playgrounds._release_port(second)


def test_push_rejects_a_different_environment(tmp_path, monkeypatch):
  instance = _instance(tmp_path)
  monkeypatch.setitem(playgrounds._instances, instance["id"], instance)

  with pytest.raises(playgrounds.PlaygroundError, match="different sample"):
    playgrounds.push_state(
        instance["id"],
        {},
        sample_id="sample",
        variant="initial",
        environment="alternate",
        sample_revision="revision-1",
        apis_dir="/apis",
        gui_bundle="/bundle",
    )

  playgrounds._instances.pop(instance["id"], None)


def test_successful_push_updates_the_stored_variant(tmp_path, monkeypatch):
  instance = _instance(tmp_path)
  monkeypatch.setitem(playgrounds._instances, instance["id"], instance)
  monkeypatch.setattr(playgrounds.http.client, "HTTPConnection", _Connection)

  playgrounds.push_state(
      instance["id"],
      {"clock": {}},
      sample_id="sample",
      variant="final",
      environment="default",
      sample_revision="revision-1",
      apis_dir="/apis",
      gui_bundle="/bundle",
  )

  assert playgrounds.list_instances()[0]["variant"] == "final"
  assert playgrounds.list_instances()[0]["environment"] == "default"
  playgrounds._instances.pop(instance["id"], None)


def test_push_error_does_not_relabel_the_instance(tmp_path, monkeypatch):
  instance = _instance(tmp_path)
  monkeypatch.setitem(playgrounds._instances, instance["id"], instance)
  monkeypatch.setattr(playgrounds.http.client, "HTTPConnection", _Connection)
  monkeypatch.setattr(_Response, "payload", b'{"errors": {"clock": "bad"}}')

  with pytest.raises(playgrounds.PlaygroundError, match="Could not load all"):
    playgrounds.push_state(
        instance["id"],
        {"clock": {}},
        sample_id="sample",
        variant="final",
        environment="default",
        sample_revision="revision-1",
        apis_dir="/apis",
        gui_bundle="/bundle",
    )

  assert instance["variant"] == "initial"
  playgrounds._instances.pop(instance["id"], None)


def test_proxy_forwards_put_requests(tmp_path, monkeypatch):
  instance = _instance(tmp_path)
  _Connection.calls.clear()
  monkeypatch.setattr(
      _Response, "payload", b'{"status": "updated", "service": "clock"}'
  )
  monkeypatch.setitem(playgrounds._instances, instance["id"], instance)
  monkeypatch.setattr(playgrounds.http.client, "HTTPConnection", _Connection)

  status, headers, body = playgrounds.proxy(
      instance["id"],
      "PUT",
      "api/services/clock/state",
      "",
      b'{"state": {}}',
      {"content-type": "application/json"},
  )

  assert status == 200
  assert headers == [("Content-Type", "application/json")]
  assert json.loads(body) == {"status": "updated", "service": "clock"}
  assert _Connection.calls == [(
      "PUT",
      "/api/services/clock/state",
      b'{"state": {}}',
      {
          "content-type": "application/json",
          "X-MultiVerse-Playground-Token": "private-token",
      },
  )]
  playgrounds._instances.pop(instance["id"], None)


def test_proxy_rewrites_child_redirect_to_public_prefix(tmp_path, monkeypatch):
  instance = _instance(tmp_path)
  monkeypatch.setitem(playgrounds._instances, instance["id"], instance)
  monkeypatch.setattr(playgrounds.http.client, "HTTPConnection", _Connection)
  monkeypatch.setattr(_Response, "location", "http://127.0.0.1:12345/assets/")

  _, headers, _ = playgrounds.proxy(
      instance["id"], "GET", "assets", "", b"", {}
  )

  assert ("Location", "/pg/pg-1/assets/") in headers
  playgrounds._instances.pop(instance["id"], None)


def test_new_sample_revision_does_not_reuse_old_playground(
    tmp_path, monkeypatch
):
  api_dir = _api_dir(tmp_path, "1")
  bundle = _bundle(tmp_path, "1")
  runtime = tmp_path / "runtime"
  runtime.mkdir()
  playgrounds._instances.clear()
  playgrounds._pending_launches.clear()
  monkeypatch.setattr(playgrounds.settings, "RUNTIME_DIR", runtime)
  monkeypatch.setattr(playgrounds.settings, "PLAYGROUND_PORT_MIN", 19200)
  monkeypatch.setattr(playgrounds.settings, "PLAYGROUND_PORT_MAX", 19210)
  monkeypatch.setattr(playgrounds, "_port_is_available", lambda _port: True)
  monkeypatch.setattr(playgrounds, "_health_ok", lambda _port, _token: True)
  monkeypatch.setattr(
      playgrounds.subprocess, "Popen", lambda *_a, **_k: _Process()
  )

  first = playgrounds.spawn(
      "sample",
      "initial",
      "default",
      "revision-1",
      {"clock": {}},
      ["clock"],
      str(api_dir),
      str(bundle),
      None,
  )
  second = playgrounds.spawn(
      "sample",
      "initial",
      "default",
      "revision-2",
      {"clock": {"value": 2}},
      ["clock"],
      str(api_dir),
      str(bundle),
      None,
  )

  assert first["id"] != second["id"]
  playgrounds._instances.clear()


def test_concurrent_matching_launches_start_one_process(tmp_path, monkeypatch):
  api_dir = _api_dir(tmp_path, "1")
  bundle = _bundle(tmp_path, "1")
  runtime = tmp_path / "runtime"
  runtime.mkdir()
  playgrounds._instances.clear()
  playgrounds._pending_launches.clear()
  launches = 0
  launch_lock = threading.Lock()

  def popen(*_args, **_kwargs):
    nonlocal launches
    with launch_lock:
      launches += 1
    return _Process()

  def health(_port, _token):
    time.sleep(0.03)
    return True

  monkeypatch.setattr(playgrounds.settings, "RUNTIME_DIR", runtime)
  monkeypatch.setattr(playgrounds.settings, "PLAYGROUND_PORT_MIN", 19300)
  monkeypatch.setattr(playgrounds.settings, "PLAYGROUND_PORT_MAX", 19310)
  monkeypatch.setattr(playgrounds, "_port_is_available", lambda _port: True)
  monkeypatch.setattr(playgrounds, "_health_ok", health)
  monkeypatch.setattr(playgrounds.subprocess, "Popen", popen)

  args = (
      "sample",
      "initial",
      "default",
      "revision-1",
      {"clock": {}},
      ["clock"],
      str(api_dir),
      str(bundle),
      None,
  )
  results = []
  threads = [
      threading.Thread(target=lambda: results.append(playgrounds.spawn(*args)))
      for _ in range(2)
  ]
  for thread in threads:
    thread.start()
  for thread in threads:
    thread.join(timeout=3)

  assert len(results) == 2
  assert results[0]["id"] == results[1]["id"]
  assert launches == 1
  playgrounds._instances.clear()


def test_launch_retries_after_a_cross_process_port_race(tmp_path, monkeypatch):
  api_dir = _api_dir(tmp_path, "1")
  bundle = _bundle(tmp_path, "1")
  runtime = tmp_path / "runtime"
  runtime.mkdir()
  playgrounds._instances.clear()
  playgrounds._pending_launches.clear()
  launched = []

  def popen(*_args, **_kwargs):
    process = _ExitedProcess() if not launched else _Process()
    launched.append(process)
    return process

  monkeypatch.setattr(playgrounds.settings, "RUNTIME_DIR", runtime)
  monkeypatch.setattr(playgrounds.settings, "PLAYGROUND_PORT_MIN", 19400)
  monkeypatch.setattr(playgrounds.settings, "PLAYGROUND_PORT_MAX", 19410)
  monkeypatch.setattr(playgrounds, "_port_is_available", lambda _port: True)
  monkeypatch.setattr(playgrounds, "_health_ok", lambda _port, _token: True)
  monkeypatch.setattr(playgrounds.subprocess, "Popen", popen)

  result = playgrounds.spawn(
      "sample",
      "initial",
      "default",
      "revision-1",
      {"clock": {}},
      ["clock"],
      str(api_dir),
      str(bundle),
      None,
  )

  assert result["sample_id"] == "sample"
  assert len(launched) == 2
  playgrounds._instances.clear()


@pytest.mark.parametrize(
    ("path", "status", "payload", "expected"),
    [
        (
            "api/services/clock/tools/read",
            200,
            {
                "result": {
                    "authorization": None,
                    "message": "benchmark",
                    "echo": "private-token",
                },
                "traceback": "private-token",
            },
            {
                "result": {
                    "authorization": None,
                    "message": "benchmark",
                    "echo": "[REDACTED]",
                }
            },
        ),
        (
            "api/services/clock/tools/read",
            500,
            {
                "error": "Tool execution failed: ValueError: private-token",
                "traceback": "private-token",
            },
            {"error": "ValueError: operation failed."},
        ),
        (
            "api/services/clock/batch",
            200,
            {
                "results": [
                    {"success": True, "result": {"authorization": None}},
                    {
                        "success": False,
                        "error": "ValueError: private-token",
                        "traceback": "private-token",
                    },
                ]
            },
            {
                "results": [
                    {"success": True, "result": {"authorization": None}},
                    {
                        "success": False,
                        "error": "ValueError: operation failed.",
                    },
                ]
            },
        ),
        (
            "api/upload-databases",
            409,
            {
                "loaded_apps": [],
                "errors": {"clock": "private-token"},
                "internal": "private-token",
            },
            {
                "loaded_apps": [],
                "errors": {"clock": "Could not load all playground state."},
            },
        ),
        (
            "api/services/clock/state",
            200,
            {
                "state": {
                    "authorization": None,
                    "email": "person@example.test",
                },
                "traceback": "private-token",
            },
            {"state": {"authorization": None, "email": "person@example.test"}},
        ),
    ],
)
def test_proxy_projects_diagnostics_and_redacts_only_known_runtime_token(
    tmp_path, monkeypatch, path, status, payload, expected
):
  instance = _instance(tmp_path)
  monkeypatch.setitem(playgrounds._instances, instance["id"], instance)
  monkeypatch.setattr(playgrounds.http.client, "HTTPConnection", _Connection)
  monkeypatch.setattr(_Response, "status", status)
  monkeypatch.setattr(_Response, "payload", json.dumps(payload).encode())
  monkeypatch.setattr(
      _Response,
      "getheaders",
      lambda _: [
          ("Content-Type", "application/json"),
          ("ETag", "upstream-bytes"),
          ("Set-Cookie", "private-token"),
          ("X-MultiVerse-Playground-Token", "private-token"),
      ],
  )
  _Connection.calls.clear()
  actual_status, headers, body = playgrounds.proxy(
      instance["id"], "POST", path, "", b"{}", {}
  )
  assert actual_status == status
  assert json.loads(body) == expected
  assert b"private-token" not in body
  assert headers == [("Content-Type", "application/json")]
  assert (
      _Connection.calls[-1][3]["X-MultiVerse-Playground-Token"]
      == "private-token"
  )
  assert instance["auth_token"] == "private-token"


@pytest.mark.parametrize(
    ("method", "path", "status", "data"),
    [
        ("GET", "assets/main.js", 200, b"console.log('ordinary asset')"),
        ("GET", "assets/main.js", 304, b""),
        ("HEAD", "api/services", 200, b""),
        ("GET", "api/services", 204, b""),
        ("GET", "api/services", 307, b""),
    ],
)
def test_proxy_preserves_asset_and_empty_response_semantics(
    tmp_path, monkeypatch, method, path, status, data
):
  instance = _instance(tmp_path)
  monkeypatch.setitem(playgrounds._instances, instance["id"], instance)
  monkeypatch.setattr(playgrounds.http.client, "HTTPConnection", _Connection)
  monkeypatch.setattr(_Response, "status", status)
  monkeypatch.setattr(_Response, "payload", data)
  result_status, _, body = playgrounds.proxy(
      instance["id"], method, path, "", b"", {}
  )
  assert result_status == status
  assert body == data


def test_proxy_does_not_publish_a_non_json_server_traceback(
    tmp_path, monkeypatch
):
  instance = _instance(tmp_path)
  monkeypatch.setitem(playgrounds._instances, instance["id"], instance)
  monkeypatch.setattr(playgrounds.http.client, "HTTPConnection", _Connection)
  monkeypatch.setattr(_Response, "status", 500)
  monkeypatch.setattr(_Response, "payload", b"Traceback private-token")
  status, _, body = playgrounds.proxy(
      instance["id"], "GET", "api/services", "", b"", {}
  )
  assert status == 500
  assert json.loads(body) == {"error": "Invalid playground API response."}


def test_public_instance_selects_compatibility_fields(tmp_path):
  instance = _instance(tmp_path)
  result = playgrounds._public(
      instance,
      {
          "services": ["clock"],
          "bundle_apis_version": "1",
          "token": "private-token",
      },
  )
  assert set(result) == {
      "id",
      "sample_id",
      "variant",
      "environment",
      "url",
      "services",
      "started_at",
      "compat",
  }
  assert result["compat"] == {"services": ["clock"], "bundle_apis_version": "1"}
  assert "private-token" not in json.dumps(result)


def test_push_selects_success_fields_and_preserves_original_state(
    tmp_path, monkeypatch
):
  instance = _instance(tmp_path)
  monkeypatch.setitem(playgrounds._instances, instance["id"], instance)
  monkeypatch.setattr(playgrounds.http.client, "HTTPConnection", _Connection)
  monkeypatch.setattr(
      _Response,
      "payload",
      b'{"loaded_apps": ["clock"], "internal": "private-token"}',
  )
  state = {"clock": {"authorization": None, "password": "benchmark-value"}}
  _Connection.calls.clear()
  result = playgrounds.push_state(
      instance["id"],
      state,
      sample_id="sample",
      variant="final",
      environment="default",
      sample_revision="revision-1",
      apis_dir="/apis",
      gui_bundle="/bundle",
  )
  assert result == {"loaded_apps": ["clock"]}
  assert json.loads(_Connection.calls[-1][2]) == state
  assert (
      _Connection.calls[-1][3]["X-MultiVerse-Playground-Token"]
      == "private-token"
  )
  assert instance["variant"] == "final"
