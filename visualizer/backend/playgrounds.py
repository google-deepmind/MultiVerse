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

"""Playground manager: spawn GUI-server subprocesses fed with sample DB state.

Each instance gets a throwaway runtime root of symlinks
  root/APIs -> <apis_dir>/APIs   root/DBs, root/Schemas likewise
  root/gui  -> <gui_bundle>/gui
and runs `python -m gui.backend.run` with PYTHONPATH=root. The GUI server
derives all its paths from __file__ without resolve() (gui/backend/server.py),
so the symlinked root becomes its PROJECT_ROOT.
"""

import atexit
import http.client
import json
import logging
import os
from pathlib import Path
import secrets
import shutil
import signal
import socket
import subprocess
import threading
import time
from urllib.parse import unquote
from urllib.parse import urlsplit
from urllib.parse import urlunsplit
import uuid

from . import output
from . import settings

logger = logging.getLogger(__name__)

_instances: dict[str, dict] = {}
_reserved_ports: set[int] = set()
_pending_launches: dict[tuple, threading.Event] = {}
_lock = threading.Lock()


class PlaygroundError(RuntimeError):
  pass


# --- bundle validation -------------------------------------------------------


def _apis_version(apis_dir: str) -> str | None:
  root = Path(apis_dir).resolve()
  manifest_path = root / ".multiverse-runtime.json"
  if not manifest_path.is_file():
    manifest_path = root / "manifest.json"
  if manifest_path.is_file():
    try:
      manifest = json.loads(manifest_path.read_text())
      version = manifest["api_version"]
      debranded = manifest["debranded"]
      if not isinstance(version, str) or not version:
        raise ValueError("missing API version")
      if not isinstance(debranded, bool):
        raise ValueError("missing debranded flag")
    except (OSError, ValueError, KeyError, TypeError) as error:
      raise PlaygroundError(
          f"Invalid API runtime manifest: {manifest_path}"
      ) from error
    if version in ("v1.0.0", "v1.1.0"):
      if not debranded:
        raise PlaygroundError("Public API releases must use debranded services")
      return version
    return version + (".debranded" if debranded else "")
  if root.name == "api_runtime":
    raise PlaygroundError(f"API runtime manifest is missing: {manifest_path}")
  return None


def _api_packages(apis_dir: str) -> set[str]:
  package_root = Path(apis_dir) / "APIs"
  if not package_root.is_dir():
    raise PlaygroundError(f"APIs directory is missing: {package_root}")
  return {
      entry.name
      for entry in package_root.iterdir()
      if entry.is_dir() and (entry / "__init__.py").is_file()
  }


def check_bundle(gui_bundle: str | None, apis_dir: str | None = None) -> dict:
  """Presence + manifest info for a GUI bundle; raises with actionable text."""
  if not gui_bundle:
    raise PlaygroundError(
        "No GUI bundle configured for this environment. Build one with"
        " visualizer/scripts/build_gui_bundle.sh and set gui_bundle."
    )
  bundle = Path(gui_bundle)
  missing = [
      str(p.relative_to(bundle))
      for p in (
          bundle / "gui" / "backend" / "run.py",
          bundle / "gui" / "backend" / "server.py",
          bundle / "gui" / "frontend" / "dist" / "index.html",
          bundle / "gui" / "frontend" / "dist" / "assets",
      )
      if not p.exists()
  ]
  if missing:
    raise PlaygroundError(
        f"GUI bundle at {bundle} is incomplete (missing: {', '.join(missing)})."
        " Rebuild it with visualizer/scripts/build_gui_bundle.sh"
    )
  manifest_file = bundle / "bundle_manifest.json"
  try:
    manifest = (
        json.loads(manifest_file.read_text()) if manifest_file.is_file() else {}
    )
  except (OSError, json.JSONDecodeError) as exc:
    raise PlaygroundError(
        f"GUI bundle manifest cannot be read: {manifest_file}: {exc}"
    ) from exc
  if not isinstance(manifest, dict):
    raise PlaygroundError(
        f"GUI bundle manifest must be a JSON object: {manifest_file}"
    )
  services = manifest.get("services")
  if (
      not isinstance(services, list)
      or not services
      or not all(isinstance(service, str) and service for service in services)
  ):
    raise PlaygroundError(
        f"GUI bundle manifest at {manifest_file} has no valid services list"
    )
  if len(services) != len(set(services)):
    raise PlaygroundError(
        f"GUI bundle manifest at {manifest_file} has duplicate services"
    )
  if apis_dir:
    expected_version = _apis_version(apis_dir)
    bundle_version = manifest.get("apis_version")
    supported_versions = manifest.get("apis_versions", [bundle_version])
    if not isinstance(supported_versions, list) or not all(
        isinstance(v, str) for v in supported_versions
    ):
      raise PlaygroundError("GUI bundle has an invalid API version list")
    if expected_version and expected_version not in supported_versions:
      raise PlaygroundError(
          "GUI bundle/API version mismatch: bundle is"
          f" {bundle_version!r}, APIs are {expected_version!r}"
      )
    if expected_version:
      manifest["apis_version"] = expected_version
    packages = _api_packages(apis_dir)
    unavailable = sorted(set(services) - packages)
    if unavailable:
      raise PlaygroundError(
          "GUI bundle does not match the selected APIs directory; bundle"
          f" services are missing from APIs: {', '.join(unavailable[:10])}"
      )
  return manifest


def compatibility(
    manifest: dict, apis_dir: str, sample_services: list[str]
) -> dict:
  """Bundle vs APIs dir vs sample service-set comparison."""
  apis_pkgs = {
      d.name
      for d in (Path(apis_dir) / "APIs").iterdir()
      if d.is_dir() and (d / "__init__.py").exists()
  }
  bundle_services = set(manifest.get("services") or [])
  wanted = set(sample_services)
  usable = wanted & apis_pkgs & bundle_services
  return {
      "services": sorted(usable),
      "missing_in_apis": sorted(wanted - apis_pkgs),
      "missing_gui_app": sorted((wanted & apis_pkgs) - bundle_services),
      "bundle_flavor": manifest.get("flavor"),
      "bundle_apis_version": manifest.get("apis_version"),
  }


# --- spawning ----------------------------------------------------------------


def _port_is_available(port: int) -> bool:
  with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
    try:
      sock.bind(("127.0.0.1", port))
      return True
    except OSError:
      return False


def _reserve_port() -> int:
  """Choose a port once per process and reserve it through server startup."""
  with _lock:
    for port in range(
        settings.PLAYGROUND_PORT_MIN, settings.PLAYGROUND_PORT_MAX
    ):
      if port not in _reserved_ports and _port_is_available(port):
        _reserved_ports.add(port)
        return port
  raise PlaygroundError("No free port in the playground range")


def _release_port(port: int) -> None:
  with _lock:
    _reserved_ports.discard(port)


def _make_runtime_root(
    instance_id: str, apis_dir: str, gui_bundle: str
) -> Path:
  root = settings.RUNTIME_DIR / instance_id
  root.mkdir(parents=True, mode=0o700, exist_ok=False)
  root.chmod(0o700)
  try:
    apis = Path(apis_dir).resolve()
    for name in ("APIs", "DBs", "Schemas", "WS_DATA", "workspace"):
      target = apis / name
      if target.exists():
        (root / name).symlink_to(target)
    (root / "gui").symlink_to(Path(gui_bundle).resolve() / "gui")
    return root
  except Exception:
    shutil.rmtree(root, ignore_errors=True)
    raise


def _health_ok(port: int, auth_token: str) -> bool:
  conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
  try:
    conn.request(
        "GET",
        "/health",
        headers={"X-MultiVerse-Playground-Token": auth_token},
    )
    return conn.getresponse().status == 200
  except OSError:
    return False
  finally:
    conn.close()


def _alive(inst: dict) -> bool:
  return inst["proc"].poll() is None and _health_ok(
      inst["port"], inst["auth_token"]
  )


def spawn(
    sample_id: str,
    variant: str,
    environment: str,
    sample_revision: str,
    state: dict,
    services: list[str],
    apis_dir: str,
    gui_bundle: str | None,
    current_time: str | None,
) -> dict:
  """Spawn or reuse one exact sample, variant, and API environment."""
  manifest = check_bundle(gui_bundle, apis_dir)
  compat = compatibility(manifest, apis_dir, services)
  usable = compat["services"]
  if not usable:
    raise PlaygroundError(
        "None of the sample's services exist in this APIs dir"
        f" (sample wants {services}; likely a naming-flavor mismatch)."
    )

  key = (
      sample_id,
      sample_revision,
      variant,
      environment,
      str(Path(apis_dir).resolve()),
      str(Path(gui_bundle).resolve()),
  )
  while True:
    with _lock:
      for inst in _instances.values():
        if inst["key"] == key and _alive(inst):
          inst["last_seen"] = time.time()
          return _public(inst, compat)
      pending = _pending_launches.get(key)
      if pending is None:
        pending = threading.Event()
        _pending_launches[key] = pending
        break
    if not pending.wait(timeout=65):
      raise PlaygroundError("Timed out waiting for the matching playground")

  instance_id = f"{sample_id[:12]}-{variant}-{uuid.uuid4().hex[:6]}"
  auth_token = secrets.token_urlsafe(32)
  root = None
  proc = None
  try:
    root = _make_runtime_root(instance_id, apis_dir, gui_bundle)
    state_file = root / "preload_db.json"
    state_file.write_text(
        json.dumps({svc: state[svc] for svc in usable if svc in state})
    )
    state_file.chmod(0o600)

    env = settings.sanitized_subprocess_env()
    env["PYTHONPATH"] = str(root)
    env["GYM_SERVICES"] = ",".join(usable)
    env["MUTATION_WARNING_ENABLED"] = "1"
    env["MULTIVERSE_PLAYGROUND_TOKEN"] = auth_token
    if current_time:
      env["CURRENT_TIME"] = current_time

    log_path = root / "server.log"
    log_path.touch(mode=0o600, exist_ok=False)
    log_path.chmod(0o600)
    port_attempts = min(
        5,
        max(1, settings.PLAYGROUND_PORT_MAX - settings.PLAYGROUND_PORT_MIN),
    )
    tail = ""
    for _attempt in range(port_attempts):
      port = _reserve_port()
      try:
        with log_path.open("a") as log_file:
          proc = subprocess.Popen(  # noqa: S603
              [
                  settings.VIZ_GUI_PYTHON,
                  "-m",
                  "gui.backend.run",
                  "--host",
                  settings.VIZ_GUI_HOST,
                  "--port",
                  str(port),
                  "--no-mcp",
                  "--preload-db",
                  str(state_file),
                  "--services",
                  *usable,
              ],
              cwd=root,
              env=env,
              stdout=log_file,
              stderr=subprocess.STDOUT,
              start_new_session=True,
          )

        deadline = time.time() + 60
        while time.time() < deadline:
          if proc.poll() is not None:
            break
          if _health_ok(port, auth_token):
            now = time.time()
            inst = {
                "id": instance_id,
                "key": key,
                "sample_id": sample_id,
                "sample_revision": sample_revision,
                "variant": variant,
                "environment": environment,
                "apis_dir": str(Path(apis_dir).resolve()),
                "gui_bundle": str(Path(gui_bundle).resolve()),
                "port": port,
                "auth_token": auth_token,
                "proc": proc,
                "root": root,
                "services": usable,
                "started_at": now,
                "last_seen": now,
            }
            with _lock:
              _instances[instance_id] = inst
            logger.info("playground %s ready on :%d", instance_id, port)
            return _public(inst, compat)
          time.sleep(0.4)

        tail = log_path.read_text()[-2000:] if log_path.is_file() else ""
        _terminate_proc(proc)
        proc = None
        if time.time() >= deadline:
          break
        logger.warning(
            "playground %s could not bind/start on :%d; trying another port",
            instance_id,
            port,
        )
      finally:
        _release_port(port)

    raise PlaygroundError(
        "Playground failed to become healthy. Server log tail:\n" + tail
    )
  except Exception:
    if proc is not None:
      _terminate_proc(proc)
    if root is not None:
      shutil.rmtree(root, ignore_errors=True)
    raise
  finally:
    with _lock:
      completed = _pending_launches.pop(key, None)
      if completed is not None:
        completed.set()


def push_state(
    instance_id: str,
    state: dict,
    *,
    sample_id: str,
    variant: str,
    environment: str,
    sample_revision: str,
    apis_dir: str,
    gui_bundle: str | None,
) -> dict:
  inst = _get(instance_id)
  if (
      inst["sample_id"] != sample_id
      or inst["sample_revision"] != sample_revision
      or inst["environment"] != environment
      or inst["apis_dir"] != str(Path(apis_dir).resolve())
      or inst["gui_bundle"] != str(Path(gui_bundle).resolve())
  ):
    raise PlaygroundError(
        "Playground belongs to a different sample or API environment"
    )
  body = json.dumps({s: state[s] for s in inst["services"] if s in state})
  conn = http.client.HTTPConnection("127.0.0.1", inst["port"], timeout=30)
  try:
    conn.request(
        "POST",
        "/api/upload-databases",
        body=body,
        headers={
            "Content-Type": "application/json",
            "X-MultiVerse-Playground-Token": inst["auth_token"],
            "X-MultiVerse-State-Format": "runtime-snapshot",
        },
    )
    resp = conn.getresponse()
    data = resp.read().decode()
  except (OSError, http.client.HTTPException) as exc:
    raise PlaygroundError(f"Could not update playground state: {exc}") from exc
  finally:
    conn.close()
  if resp.status != 200:
    raise PlaygroundError(f"upload-databases -> {resp.status}: {data[:500]}")
  try:
    payload = json.loads(data) if data else {}
  except json.JSONDecodeError as exc:
    raise PlaygroundError("upload-databases returned invalid JSON") from exc
  if payload.get("errors"):
    raise PlaygroundError(
        f"Could not load all playground state: {payload['errors']}"
    )
  with _lock:
    inst["variant"] = variant
    inst["key"] = (
        sample_id,
        sample_revision,
        variant,
        environment,
        inst["apis_dir"],
        inst["gui_bundle"],
    )
    inst["last_seen"] = time.time()
  return output.redact_known_value(
      output.select(payload, ("loaded_apps",)), inst["auth_token"]
  )


def heartbeat(instance_id: str) -> None:
  _get(instance_id)["last_seen"] = time.time()


def stop(instance_id: str) -> None:
  with _lock:
    inst = _instances.pop(instance_id, None)
  if inst:
    _terminate_proc(inst["proc"])
    shutil.rmtree(inst["root"], ignore_errors=True)
    logger.info("playground %s stopped", instance_id)


def list_instances() -> list[dict]:
  with _lock:
    items = list(_instances.values())
  return [_public(i) for i in items if i["proc"].poll() is None]


def _get(instance_id: str) -> dict:
  with _lock:
    inst = _instances.get(instance_id)
  if inst is None or inst["proc"].poll() is not None:
    raise PlaygroundError(f"No running playground {instance_id!r}")
  return inst


def _public(inst: dict, compat: dict | None = None) -> dict:
  out = {
      "id": inst["id"],
      "sample_id": inst["sample_id"],
      "variant": inst["variant"],
      "environment": inst["environment"],
      "url": f"/pg/{inst['id']}/",
      "services": inst["services"],
      "started_at": inst["started_at"],
  }
  if compat:
    out["compat"] = output.select(compat, output.COMPAT_FIELDS)
  return out


# --- lifecycle ---------------------------------------------------------------


def _terminate_proc(proc: subprocess.Popen) -> None:
  if proc.poll() is not None:
    return
  try:
    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
  except (ProcessLookupError, PermissionError):
    proc.terminate()
  try:
    proc.wait(timeout=5)
  except subprocess.TimeoutExpired:
    try:
      os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
      proc.kill()
    proc.wait(timeout=5)


def proxy(
    instance_id: str,
    method: str,
    path: str,
    query: str,
    body: bytes,
    headers: dict[str, str],
) -> tuple[int, list[tuple[str, str]], bytes]:
  """Forward one same-origin browser request to a private GUI process."""
  inst = _get(instance_id)
  target = "/" + path.lstrip("/") + (f"?{query}" if query else "")
  forwarded_headers = {
      name: value
      for name, value in headers.items()
      if name.lower() in {"accept", "content-type", "if-none-match"}
  }
  forwarded_headers["X-MultiVerse-Playground-Token"] = inst["auth_token"]
  conn = http.client.HTTPConnection("127.0.0.1", inst["port"], timeout=30)
  try:
    conn.request(
        method, target, body=body if body else None, headers=forwarded_headers
    )
    response = conn.getresponse()
    data = response.read()
    response_headers = [
        (name, value)
        for name, value in response.getheaders()
        if name.lower()
        in {"content-type", "cache-control", "etag", "last-modified"}
    ]
    location = response.getheader("Location")
    if location:
      parsed = urlsplit(location)
      location_path = (
          parsed.path if parsed.path.startswith("/") else f"/{parsed.path}"
      )
      response_headers.append((
          "Location",
          urlunsplit((
              "",
              "",
              f"/pg/{instance_id}{location_path}",
              parsed.query,
              parsed.fragment,
          )),
      ))
  except (OSError, http.client.HTTPException) as exc:
    raise PlaygroundError(f"Playground request failed: {exc}") from exc
  finally:
    conn.close()
  inst["last_seen"] = time.time()
  public_path = unquote(path).strip("/")
  # JSON API responses are distinct from static assets. HEAD, redirects and
  # no-content responses must keep their HTTP body semantics.
  if (
      method != "HEAD"
      and response.status not in (204, 304)
      and not 300 <= response.status < 400
      and (
          public_path.startswith("api/")
          or public_path == "health"
          or response.status >= 400
      )
  ):
    try:
      payload = json.loads(data)
      if not isinstance(payload, dict):
        raise ValueError("Expected an object")
      payload = output.redact_known_value(payload, inst["auth_token"])
      public = output.playground_payload(public_path, payload, response.status)
    except (ValueError, TypeError, AttributeError):
      public = {"error": "Invalid playground API response."}
    projected = json.dumps(public).encode()
    if projected != data:
      # Upstream validators describe the original bytes, not this projection.
      response_headers = [
          (name, value)
          for name, value in response_headers
          if name.lower() not in {"content-type", "etag", "last-modified"}
      ]
      response_headers.append(("Content-Type", "application/json"))
    data = projected
  response_headers = [
      (name, value.replace(inst["auth_token"], "[REDACTED]"))
      for name, value in response_headers
  ]
  return response.status, response_headers, data


def _reaper() -> None:
  while True:
    time.sleep(30)
    now = time.time()
    with _lock:
      stale = [
          iid
          for iid, inst in _instances.items()
          if inst["proc"].poll() is not None
          or now - inst["last_seen"] > settings.VIZ_IDLE_TIMEOUT_S
          or now - inst["started_at"] > settings.VIZ_PLAYGROUND_MAX_AGE_S
      ]
    for iid in stale:
      stop(iid)


def shutdown_all() -> None:
  with _lock:
    ids = list(_instances)
  for iid in ids:
    stop(iid)


threading.Thread(target=_reaper, daemon=True).start()
atexit.register(shutdown_all)
