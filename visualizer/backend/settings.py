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

"""Visualizer configuration, entirely env-overridable.

Environments pair an APIs dir with a GUI bundle built for the same service
naming:
  VIZ_ENVIRONMENTS='{"default": {"apis_dir": "...", "gui_bundle": "..."}}'
or the single-environment shorthand VIZ_APIS_DIR / VIZ_GUI_BUNDLE.
"""

import json
import os
from pathlib import Path
import sys
import tempfile

VISUALIZER_ROOT = Path(__file__).resolve().parent.parent

VIZ_PORT = int(os.environ.get("VIZ_PORT", "7500"))
VIZ_HOST = os.environ.get("VIZ_HOST", "127.0.0.1")
VIZ_READ_ONLY = os.environ.get("VIZ_READ_ONLY", "0") == "1"
# Playground servers stay private. Browsers reach them through the main
# visualizer's same-origin proxy.
VIZ_GUI_HOST = os.environ.get("VIZ_GUI_HOST", "127.0.0.1")
VIZ_DATA_DIR = Path(
    os.environ.get("VIZ_DATA_DIR", str(VISUALIZER_ROOT / "data"))
)
VIZ_IDLE_TIMEOUT_S = int(os.environ.get("VIZ_IDLE_TIMEOUT_S", "900"))
# Hard cap on playground lifetime regardless of heartbeats (zombie guard).
VIZ_PLAYGROUND_MAX_AGE_S = int(
    os.environ.get("VIZ_PLAYGROUND_MAX_AGE_S", "3600")
)

_port_range = os.environ.get("VIZ_PLAYGROUND_PORT_RANGE", "10000-20000")
PLAYGROUND_PORT_MIN, PLAYGROUND_PORT_MAX = (
    int(x) for x in _port_range.split("-")
)

# Python used for env workers and GUI subprocesses. Must have the `apis`
# extra deps available (the API packages import them at DB-init time), plus
# starlette/uvicorn/time-machine for the GUI server.
VIZ_WORKER_PYTHON = os.environ.get("VIZ_WORKER_PYTHON", sys.executable)
VIZ_GUI_PYTHON = os.environ.get("VIZ_GUI_PYTHON", VIZ_WORKER_PYTHON)


def validate_security_settings() -> None:
  """Validate settings around the private playground process boundary."""
  # Child GUI servers have no user-facing login. The manager gives each one a
  # private per-process credential and proxies requests to it, so it must never
  # be bound to a public interface.
  if VIZ_GUI_HOST != "127.0.0.1":
    raise RuntimeError("VIZ_GUI_HOST must be 127.0.0.1")


def sanitized_subprocess_env() -> dict[str, str]:
  """Copy process settings without forwarding parent credentials."""
  sensitive_fragments = (
      "TOKEN",
      "SECRET",
      "PASSWORD",
      "PASSWD",
      "CREDENTIAL",
      "COOKIE",
      "SESSION",
  )
  return {
      name: value
      for name, value in os.environ.items()
      if not any(fragment in name.upper() for fragment in sensitive_fragments)
      and not name.upper().endswith(("_KEY", "_KEY_ID"))
  }


def _default_gui_bundle() -> str | None:
  candidate = VISUALIZER_ROOT / "bundles" / "default"
  return str(candidate) if candidate.is_dir() else None


def _default_apis_dir(api_version: str | None = None) -> str | None:
  """Materialize the selected public runtime from its versioned archive."""
  repository = VISUALIZER_ROOT.parent
  if not (repository / "api_runtime" / "manifest.json").is_file():
    return None
  from multiverse_cli.runtime import resolve_api_runtime_root

  return resolve_api_runtime_root(api_version, repository)


def load_environments() -> dict[str, dict[str, str | None]]:
  """Named {name: {apis_dir, gui_bundle}} pairs.

  Priority: VIZ_ENVIRONMENTS JSON > data/environments.json > shorthand
  VIZ_APIS_DIR/VIZ_GUI_BUNDLE (falling back to repo-relative defaults).
  """
  raw = os.environ.get("VIZ_ENVIRONMENTS")
  if not raw:
    cfg_file = VIZ_DATA_DIR / "environments.json"
    if cfg_file.is_file():
      raw = cfg_file.read_text()
  if raw:
    envs = json.loads(raw)
    if isinstance(envs, dict) and envs:
      for config in envs.values():
        if not config.get("apis_dir") and config.get("api_version"):
          config["apis_dir"] = _default_apis_dir(config["api_version"])
      return envs

  apis_dir = os.environ.get("VIZ_APIS_DIR")
  gui_bundle = os.environ.get("VIZ_GUI_BUNDLE") or _default_gui_bundle()
  if apis_dir:
    return {"default": {"apis_dir": apis_dir, "gui_bundle": gui_bundle}}
  from multiverse_cli.release import get_api_version
  from multiverse_cli.release import SUPPORTED_API_VERSIONS

  selected = get_api_version()
  versions = [selected, *(v for v in SUPPORTED_API_VERSIONS if v != selected)]
  environments = {}
  for version in versions:
    if apis_dir := _default_apis_dir(version):
      environments[version] = {
          "apis_dir": apis_dir,
          "gui_bundle": gui_bundle,
          "api_version": version,
      }
  return environments


ENVIRONMENTS = load_environments()


def get_environment(name: str | None = None) -> tuple[str, dict]:
  """(name, {apis_dir, gui_bundle}) for `name`, or the first configured."""
  if not ENVIRONMENTS:
    raise RuntimeError(
        "No environments configured. Set VIZ_APIS_DIR (dir containing APIs/,"
        " DBs/, Schemas/) or VIZ_ENVIRONMENTS."
    )
  if name is None:
    name = next(iter(ENVIRONMENTS))
  if name not in ENVIRONMENTS:
    raise KeyError(f"Unknown environment {name!r}; have {list(ENVIRONMENTS)}")
  return name, ENVIRONMENTS[name]


SAMPLES_DIR = VIZ_DATA_DIR / "samples"
ENV_CACHE_DIR = VIZ_DATA_DIR / "env_cache"
# Playground runtime roots are directories of symlinks INTO the APIs content.
# They live under the system temp dir — never inside the repo/data dir — so
# repo-walking tools (linters, formatters, grep -r) can't traverse the
# symlinks and touch content that must stay pristine.
_runtime_override = os.environ.get("VIZ_RUNTIME_DIR")
RUNTIME_DIR = (
    Path(_runtime_override)
    if _runtime_override
    else Path(tempfile.mkdtemp(prefix=f"multiverse-viz-runtime-{os.getuid()}-"))
)


def _ensure_private_dir(path: Path) -> None:
  if path.is_symlink():
    raise RuntimeError(f"Refusing symlinked visualizer directory: {path}")
  path.mkdir(parents=True, mode=0o700, exist_ok=True)
  stat = path.stat()
  if hasattr(os, "getuid") and stat.st_uid != os.getuid():
    raise RuntimeError(f"Visualizer directory is owned by another user: {path}")
  path.chmod(0o700)


for _d in (VIZ_DATA_DIR, SAMPLES_DIR, ENV_CACHE_DIR, RUNTIME_DIR):
  _ensure_private_dir(_d)
