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

"""Check harness discovery against the API packages and committed schemas.

These tests require importable API packages. Host-side runs skip them when
the corpus is unavailable. MULTIVERSE_REQUIRE_DISCOVERY_PARITY=1 makes
that condition a collection failure in the harness-image CI job.

The served tool-name set must match the schemas used by the bare harness agent.
Every _function_map entry must resolve to an importable target so that
discovery cannot silently omit tools."""

import glob
import importlib
import json
import os
import subprocess
import sys

import pytest


def _roots():
  """(api_root, schemas_dir) from the container layout or the repo symlinks."""
  repo_root = os.path.abspath(
      os.path.join(os.path.dirname(__file__), "../../../..")
  )
  for root in ("/content", repo_root):
    apis = os.path.join(root, "APIs")
    schemas = os.path.join(root, "Schemas")
    if os.path.isdir(apis) and os.path.isdir(schemas):
      return apis, schemas
  return None, None


API_ROOT, SCHEMAS_DIR = _roots()


def _schema_modules():
  if not SCHEMAS_DIR:
    return []
  return sorted(
      os.path.basename(p)[:-5]
      for p in glob.glob(os.path.join(SCHEMAS_DIR, "*.json"))
  )


def _api_importability():
  """Return whether the real packages import, plus a useful failure reason.

  Probes in a SUBPROCESS: this runs at collection time, and importing the
  sentinel in-process plants the API packages (lazy common_utils modules) in
  sys.modules for the whole suite. freezegun's module scanner then getattr's
  them, triggering import-time side effects (call_logger's makedirs of
  /content/call_logs), which crashes freeze_time mid-start on hosts where
  /content isn't writable and leaves the entire suite on a frozen clock.
  A failed in-process probe pollutes the same way (partial imports linger).
  """
  if not API_ROOT:
    return False, "no APIs/ and Schemas/ corpus was found"
  mods = _schema_modules()
  sentinel = next(
      (m for m in ("messages", "device_setting", "gridwell_mail") if m in mods),
      None,
  )
  if not sentinel:
    return False, "the schema corpus has no known import sentinel"
  try:
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            f"import sys; sys.path.insert(0, {API_ROOT!r}); import {sentinel}",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
  except subprocess.TimeoutExpired:
    return False, f"importing API sentinel {sentinel!r} exceeded 30 seconds"
  if probe.returncode != 0:
    detail = (probe.stderr or probe.stdout).strip()
    return False, (
        f"API sentinel {sentinel!r} failed to import"
        + (f": {detail}" if detail else "")
    )
  # Only the tests themselves (which run gated on this returning True) need
  # the real packages on sys.path.
  if API_ROOT not in sys.path:
    sys.path.insert(0, API_ROOT)
  return True, ""


def _required_mode():
  raw = os.environ.get("MULTIVERSE_REQUIRE_DISCOVERY_PARITY")
  if raw in (None, "", "0"):
    return False
  if raw == "1":
    return True
  raise RuntimeError(
      "MULTIVERSE_REQUIRE_DISCOVERY_PARITY must be exactly '0' or '1'"
  )


APIS_IMPORTABLE, API_UNAVAILABLE_REASON = _api_importability()
if _required_mode() and not APIS_IMPORTABLE:
  raise RuntimeError(
      "required harness discovery parity corpus is unavailable: "
      + API_UNAVAILABLE_REASON
  )


pytestmark = pytest.mark.skipif(
    not APIS_IMPORTABLE,
    reason=(
        "real API packages not importable (run inside the harness container): "
        + API_UNAVAILABLE_REASON
    ),
)


@pytest.mark.parametrize("module", _schema_modules())
def test_discovery_serves_exactly_the_committed_schema(module):
  """caveat 4: the harness serves the committed JSON FD verbatim — same tool
  set, and byte-identical parameters/description per tool — so the harness
  agent and the bare harness agent see identical declarations. Each tool is bound
  to a callable via _function_map, and nothing extra is served."""
  from multiverse.tool_server.serving import discover_tools_from_code

  with open(os.path.join(SCHEMAS_DIR, f"{module}.json")) as f:
    data = json.load(f)
  items = data if isinstance(data, list) else list(data.values())
  by_name = {it["name"]: it for it in items}

  discovered = discover_tools_from_code(
      API_ROOT, [module], schemas_dir=SCHEMAS_DIR
  )
  assert (
      module in discovered
  ), f"{module}: discovery silently dropped a committed API package"
  served = discovered[module]

  assert set(served) == set(by_name), (
      f"{module}: served tool set != committed JSON. "
      f"missing={sorted(set(by_name) - set(served))} "
      f"extra={sorted(set(served) - set(by_name))}"
  )
  for name, item in by_name.items():
    spec = served[name]["spec"]
    assert spec.get("parameters") == item.get(
        "parameters"
    ), f"{module}.{name}: served parameters differ from the committed JSON"
    assert spec.get("description") == item.get(
        "description"
    ), f"{module}.{name}: served description differs from the committed JSON"
    assert callable(
        served[name]["func"]
    ), f"{module}.{name}: not bound to a func"


def test_all_function_map_entries_resolve():
  """caveat 3: every _function_map fqn resolves to an importable target."""
  dangling = {}
  for module in _schema_modules():
    try:
      pkg = importlib.import_module(module)
    except Exception as e:  # noqa: BLE001
      dangling[module] = f"package import failed: {e}"
      continue
    fmap = getattr(pkg, "_function_map", None)
    if not isinstance(fmap, dict):
      continue
    bad = []
    for public, fqn in fmap.items():
      try:
        module_path, func_name = str(fqn).rsplit(".", 1)
        getattr(importlib.import_module(module_path), func_name)
      except Exception as e:  # noqa: BLE001
        bad.append(f"{public} -> {fqn}: {e}")
    if bad:
      dangling[module] = bad
  assert not dangling, f"dangling _function_map fqns: {dangling}"
