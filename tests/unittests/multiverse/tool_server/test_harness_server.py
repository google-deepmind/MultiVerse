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

"""Tests for serve_harness tool discovery and registration.

gridwell_mail (and other modules) re-export submodule functions via
`__getattr__` with disambiguated names (e.g. `list_messages`,
`list_drafts`, `list_threads` all aliasing different `list` functions).
The tool_spec decorator hard-codes `spec['name'] = func.__name__` (= 'list'
for all three), so a dedupe on `spec['name']` would collapse seven distinct
gridwell_mail tools down to one, whichever submodule won the import-order race, and
a `gridwell_mail_list` call could return drafts when messages were asked for.
Discovery therefore names tools from each package's `_function_map`. The
LLM-agent path loads tool schemas from pre-generated Schemas/<module>.json
with the disambiguated names.
"""

import json
import os
from pathlib import Path
import sys
import types

from multiverse_cli.runtime import resolve_api_runtime_root
import pytest


@pytest.mark.parametrize(
    "command",
    (
        "uv pip install -r /content/APIs/requirements.txt",
        "uv pip install --no-cache -r '/content/APIs/requirements.txt'",
        "uv pip install --requirement=/content/APIs/requirements.txt --quiet",
    ),
)
def test_bundled_api_requirements_install_recognizes_trivial_variants(command):
  from multiverse.tool_server import harness_server as serve_harness

  assert serve_harness._is_bundled_api_requirements_install(command) is True


@pytest.mark.parametrize(
    "command",
    (
        "pip install -r /content/APIs/requirements.txt",
        "uv pip install -r /tmp/requirements.txt",
        "uv pip install -r /content/APIs/requirements.txt extra-package",
    ),
)
def test_bundled_api_requirements_install_rejects_other_installs(command):
  from multiverse.tool_server import harness_server as serve_harness

  assert serve_harness._is_bundled_api_requirements_install(command) is False


def test_db_init_skips_bundled_api_requirements_install(monkeypatch):
  from multiverse.tool_server import harness_server as serve_harness

  invoked = []
  monkeypatch.setattr(
      serve_harness.subprocess,
      "run",
      lambda *args, **kwargs: invoked.append((args, kwargs)),
  )

  serve_harness.run_db_init(
      "!uv pip install -r /content/APIs/requirements.txt\nvalue = 1",
      "/content/APIs",
  )

  assert invoked == []


def test_db_init_skips_uv_bootstrap_install(monkeypatch):
  from multiverse.tool_server import harness_server as serve_harness

  invoked = []
  monkeypatch.setattr(
      serve_harness.subprocess,
      "run",
      lambda *args, **kwargs: invoked.append((args, kwargs)),
  )

  serve_harness.run_db_init("!pip install uv\nvalue = 1", "/content/APIs")

  assert invoked == []


def test_local_api_root_uses_only_the_debranded_runtime(monkeypatch):
  from multiverse_cli import runtime

  from multiverse.tool_server import harness_server as serve_harness

  expected = "/cache/runtime/APIs"
  monkeypatch.setattr(serve_harness.os.path, "exists", lambda _path: False)
  selected = []
  monkeypatch.setattr(
      runtime,
      "resolve_api_source_root",
      lambda version: selected.append(version) or expected,
  )
  assert serve_harness.resolve_api_root(None) == expected
  assert selected == [serve_harness.get_api_version()]


def _fake_func_with_spec(spec_name: str, return_value, module="fake_pkg.sub"):
  """Build a function carrying a `.spec` dict the way @tool_spec does.

  `module` sets `__module__` to mimic a function defined in a real package
  submodule — discovery groups same-named tools by (spec['name'], __module__)
  and skips functions whose __module__ is rooted in another package.
  """

  def f(**kwargs):
    return return_value

  f.spec = {"name": spec_name, "description": "fake", "parameters": {}}
  f.__module__ = module
  return f


def _build_collision_modules():
  """Fake `gridwell_mail`-shaped package: three `list` functions (all with
  spec['name'] == 'list') defined in different submodules and registered
  under disambiguated names in `_function_map` — the exact shape that
  collided when discovery deduped on spec['name']. Returns
  {module_name: module} for sys.modules injection."""
  pkg = types.ModuleType("fake_gridwell_mail")
  pkg.__path__ = []  # mark as a package
  messages = types.ModuleType("fake_gridwell_mail.Messages")
  drafts = types.ModuleType("fake_gridwell_mail.Drafts")
  threads = types.ModuleType("fake_gridwell_mail.Threads")
  messages.list = _fake_func_with_spec(
      "list", {"messages": []}, module="fake_gridwell_mail.Messages"
  )
  drafts.list = _fake_func_with_spec(
      "list", {"drafts": []}, module="fake_gridwell_mail.Drafts"
  )
  threads.list = _fake_func_with_spec(
      "list", {"threads": []}, module="fake_gridwell_mail.Threads"
  )
  pkg._function_map = {
      "list_messages": "fake_gridwell_mail.Messages.list",
      "list_drafts": "fake_gridwell_mail.Drafts.list",
      "list_threads": "fake_gridwell_mail.Threads.list",
  }
  return {
      "fake_gridwell_mail": pkg,
      "fake_gridwell_mail.Messages": messages,
      "fake_gridwell_mail.Drafts": drafts,
      "fake_gridwell_mail.Threads": threads,
  }


def _discover(pkg_name: str, modules: dict):
  """Run discovery against the given in-memory modules ({module_name: module})
  through the production JSON path: a temp Schemas/<pkg>.json is synthesized
  from each package's `_function_map` (the binding) and the bound funcs' `.spec`
  (parameters/description), then discover_tools_from_code reads it. This is how
  the real flow works — the committed JSON is the FD source, never func.spec."""
  import json
  import shutil
  import tempfile

  from multiverse.tool_server.serving import discover_tools_from_code

  for name, mod in modules.items():
    sys.modules[name] = mod
  tmpdir = tempfile.mkdtemp()
  try:
    for name, mod in modules.items():
      fmap = getattr(mod, "_function_map", None)
      if not isinstance(fmap, dict):
        continue
      items = []
      for public, fqn in fmap.items():
        mp, fn = fqn.rsplit(".", 1)
        spec = getattr(sys.modules[mp], fn).spec
        items.append({
            "name": public,
            "description": spec.get("description", ""),
            "parameters": spec.get("parameters", {}),
        })
      with open(os.path.join(tmpdir, f"{name}.json"), "w") as fh:
        json.dump(items, fh)
    return discover_tools_from_code(
        "/nonexistent", [pkg_name], schemas_dir=tmpdir
    )
  finally:
    for name in modules:
      sys.modules.pop(name, None)
    shutil.rmtree(tmpdir, ignore_errors=True)


def test_discover_tools_disambiguates_submodule_aliases():
  """Three distinct list-aliases (list_messages, list_drafts, list_threads)
  must all survive discovery, even though their @tool_spec records the
  Python function name ('list') as spec['name']."""
  result = _discover("fake_gridwell_mail", _build_collision_modules())

  assert "fake_gridwell_mail" in result, "module not discovered at all"
  tools = result["fake_gridwell_mail"]
  assert (
      "list_messages" in tools
  ), f"list_messages missing — collision dropped it. Got: {list(tools)}"
  assert (
      "list_drafts" in tools
  ), f"list_drafts missing — collision dropped it. Got: {list(tools)}"
  assert (
      "list_threads" in tools
  ), f"list_threads missing — collision dropped it. Got: {list(tools)}"


def test_discover_tools_routes_call_to_correct_alias():
  """Confirm that calling tools['list_messages'].func actually returns
  the messages payload (not drafts). If discover_tools collapses aliases,
  whichever survives wins all the calls."""
  result = _discover("fake_gridwell_mail", _build_collision_modules())
  tools = result["fake_gridwell_mail"]

  assert tools["list_messages"]["func"]() == {"messages": []}
  assert tools["list_drafts"]["func"]() == {"drafts": []}
  assert tools["list_threads"]["func"]() == {"threads": []}


def test_register_tool_endpoints_uses_attribute_name():
  """The registered URL/MCP tool name must use the disambiguated public
  name (`list_messages`), not `spec['name']` (`list`). Otherwise multiple
  aliases collide on a single URL."""
  from fastapi import FastAPI

  from multiverse.tool_server.dispatch import register_rest_tool_endpoints
  from multiverse.tool_server.filesystem import DEFAULT_AGENT_FILE_ROOT

  result = _discover("fake_gridwell_mail", _build_collision_modules())
  tools = result["fake_gridwell_mail"]

  app = FastAPI()
  register_rest_tool_endpoints(
      app,
      "fake_gridwell_mail",
      tools,
      harness_type="opencode",
      agent_file_root=DEFAULT_AGENT_FILE_ROOT,
  )

  routes = [
      r.path
      for r in app.routes
      if getattr(r, "path", "").startswith("/fake_gridwell_mail/")
  ]
  assert (
      "/fake_gridwell_mail/list_messages" in routes
  ), f"messages route missing. Got: {routes}"
  assert (
      "/fake_gridwell_mail/list_drafts" in routes
  ), f"drafts route missing. Got: {routes}"
  assert (
      "/fake_gridwell_mail/list_threads" in routes
  ), f"threads route missing. Got: {routes}"


# --- _function_map is the canonical discovery source -------------------------


def test_function_map_is_primary_source_and_resolves_submodule_fqns():
  """A package's `_function_map` ({public_name: 'module.func'}) is the
  authoritative tool set/naming — the same registry Scripts/generate_schemas.py
  reads. Discovery must:
    - name the tool by the MAP KEY (`get_user_profile`), not spec['name']
      (`getProfile`);
    - resolve the function from its fqn even though it lives in a SUBMODULE
      that an import of `<mod>.<mod>` alone does not load;
    - ignore stray decorated attributes that aren't in the map.
  """
  pkg = types.ModuleType("fake_svc")
  pkg.__path__ = []  # mark as a package
  users = types.ModuleType("fake_svc.Users")
  get_profile = _fake_func_with_spec(
      "getProfile", {"profile": 1}, module="fake_svc.Users"
  )
  # Both the bare and curated aliases exist as attributes (as in real gridwell_mail),
  # plus a decorated function NOT registered in the map.
  users.getProfile = get_profile
  users.get_user_profile = get_profile
  users.unregistered = _fake_func_with_spec(
      "unregistered", {"x": 0}, module="fake_svc.Users"
  )
  pkg._function_map = {"get_user_profile": "fake_svc.Users.getProfile"}

  result = _discover("fake_svc", {"fake_svc": pkg, "fake_svc.Users": users})

  tools = result["fake_svc"]
  assert set(tools) == {"get_user_profile"}, (
      "tool name must come from the _function_map key and unregistered"
      f" functions must be ignored. Got: {sorted(tools)}"
  )
  assert tools["get_user_profile"]["func"]() == {"profile": 1}
  assert tools["get_user_profile"]["spec"]["name"] == "get_user_profile"


def test_package_without_function_map_is_not_served():
  """A package with NO `_function_map` is deliberately not served: the schema
  generator skips it too (no Schemas/<module>.json), so the bare harness agent
  never sees it — serving it from the harness would CREATE a discrepancy.
  Decorated attributes present on such a package must be ignored."""
  from multiverse.tool_server import harness_server as serve_harness

  mod = types.ModuleType("fake_no_map")
  mod.some_tool = _fake_func_with_spec(
      "some_tool", {"ok": True}, module="fake_no_map.sub"
  )
  # no _function_map attribute at all

  sys.modules["fake_no_map"] = mod
  try:
    result = serve_harness.discover_tools("/nonexistent", ["fake_no_map"])
  finally:
    sys.modules.pop("fake_no_map", None)

  assert "fake_no_map" not in result, (
      "a package without _function_map must not be served (the generator"
      f" skips it). Got: {result}"
  )


def test_committed_json_is_the_served_fd(tmp_path):
  """When a committed Schemas/<mod>.json exists, the served FD comes from the
  JSON (the artifact the bare harness agent reads — e.g. the minified Google
  schemas), while execution still binds to the real function via
  _function_map. The code's own fuller @tool_spec must NOT leak through."""
  import json as _json

  from multiverse.tool_server.serving import discover_tools_from_code

  pkg = types.ModuleType("fake_svc2")
  pkg.__path__ = []
  sub = types.ModuleType("fake_svc2.sub")
  create = _fake_func_with_spec(
      "create", {"created": True}, module="fake_svc2.sub"
  )
  # The code's @tool_spec carries a FULLER surface (extra `deep` field, verbose
  # description) — what serving func.spec would have exposed.
  create.spec = {
      "name": "create",
      "description": "verbose code description",
      "parameters": {
          "type": "object",
          "properties": {"a": {"type": "string"}, "deep": {"type": "object"}},
          "required": ["a"],
      },
  }
  sub.create = create
  pkg._function_map = {"create_thing": "fake_svc2.sub.create"}

  schemas_dir = tmp_path / "Schemas"
  schemas_dir.mkdir()
  # Committed JSON: minified (no `deep`), terse description, public name.
  (schemas_dir / "fake_svc2.json").write_text(
      _json.dumps([{
          "name": "create_thing",
          "description": "minified",
          "parameters": {
              "type": "object",
              "properties": {"a": {"type": "string"}},
              "required": ["a"],
          },
      }])
  )

  sys.modules["fake_svc2"] = pkg
  sys.modules["fake_svc2.sub"] = sub
  try:
    result = discover_tools_from_code(
        "/nonexistent", ["fake_svc2"], schemas_dir=str(schemas_dir)
    )
  finally:
    sys.modules.pop("fake_svc2", None)
    sys.modules.pop("fake_svc2.sub", None)

  tool = result["fake_svc2"]["create_thing"]
  # FD served == the JSON, NOT the code's fuller .spec.
  assert tool["spec"]["description"] == "minified"
  assert set(tool["spec"]["parameters"]["properties"]) == {"a"}
  assert "deep" not in tool["spec"]["parameters"]["properties"]
  # Execution still bound to the real function.
  assert tool["func"]() == {"created": True}


def test_missing_committed_json_raises(tmp_path):
  """A servable package (has _function_map) whose committed JSON is absent must
  FAIL LOUDLY, not silently serve the code's fuller @tool_spec — that would
  break FD parity with the bare harness agent."""
  from multiverse.tool_server.serving import discover_tools_from_code

  pkg = types.ModuleType("fake_svc3")
  pkg.__path__ = []
  sub = types.ModuleType("fake_svc3.sub")
  sub.do = _fake_func_with_spec("do", {"ok": True}, module="fake_svc3.sub")
  pkg._function_map = {"do_it": "fake_svc3.sub.do"}

  empty_schemas = tmp_path / "Schemas"
  empty_schemas.mkdir()  # no fake_svc3.json inside

  sys.modules["fake_svc3"] = pkg
  sys.modules["fake_svc3.sub"] = sub
  try:
    with pytest.raises(FileNotFoundError, match="fake_svc3"):
      discover_tools_from_code(
          "/nonexistent", ["fake_svc3"], schemas_dir=str(empty_schemas)
      )
  finally:
    sys.modules.pop("fake_svc3", None)
    sys.modules.pop("fake_svc3.sub", None)


# --- Regression: underscore-prefixed params on the REST path (by_alias) -------


def _capturing_tool(spec):
  """A fake tool that records the kwargs it was actually invoked with."""
  received = {}

  def f(**kwargs):
    received.update(kwargs)
    return {"ok": True, "received": dict(kwargs)}

  f.spec = spec
  return f, received


def test_rest_handler_preserves_underscore_param():
  """workday's tools take a real `_include` param. Pydantic renames the field
  to `include` (a field can't start with `_`) with alias `_include`; the REST
  handler's model_dump(by_alias=True) must dump it back as `_include` so the
  function is called with the original name. Regression for the REST path
  (used by OpenClaw). Without by_alias the function gets `include=` and the
  real `_include` argument is lost."""
  from fastapi import FastAPI
  from fastapi.testclient import TestClient

  from multiverse.tool_server.harness_server import register_tool_endpoints

  spec = {
      "description": "fake",
      "parameters": {
          "type": "object",
          "properties": {"_include": {"type": "string"}},
      },
  }
  func, received = _capturing_tool(spec)
  app = FastAPI()
  register_tool_endpoints(
      app, "workday_fake", {"get_thing": {"func": func, "spec": spec}}
  )
  client = TestClient(app)

  resp = client.post("/workday_fake/get_thing", json={"_include": "contacts"})
  assert resp.status_code == 200, resp.text
  assert received == {
      "_include": "contacts"
  }, f"expected underscore param preserved, function received {received}"


def test_rest_filesystem_tool_uses_immutable_broker_copy(tmp_path, monkeypatch):
  """The REST transport must enforce the same broker as MCP."""
  from fastapi import FastAPI
  from fastapi.testclient import TestClient

  from multiverse.tool_server import harness_server as serve_harness
  from multiverse.tool_server.filesystem import prepare_agent_file_root

  root = prepare_agent_file_root(str(tmp_path / "scratch"))
  source = os.path.join(root, "upload.txt")
  with open(source, "wb") as file:
    file.write(b"safe-content")
  received = {}

  def upload_file(file_path):
    received["file_path"] = file_path
    with open(file_path, "rb") as file:
      return file.read().decode()

  spec = {
      "name": "upload_file",
      "parameters": {
          "type": "object",
          "properties": {"file_path": {"type": "string"}},
          "required": ["file_path"],
      },
  }
  monkeypatch.setattr(serve_harness, "_AGENT_FILE_ROOT", root)
  app = FastAPI()
  serve_harness.register_tool_endpoints(
      app, "slick", {"upload_file": {"func": upload_file, "spec": spec}}
  )
  serve_harness.call_log.clear()
  try:
    response = TestClient(app).post(
        "/slick/upload_file", json={"file_path": source}
    )
    assert response.status_code == 200
    assert response.json()["result"] == "safe-content"
    assert received["file_path"] != source
    assert not os.path.exists(received["file_path"])
    assert serve_harness.call_log[-1]["args"] == {"file_path": source}
  finally:
    serve_harness.call_log.clear()


def test_rest_media_tool_persists_semantic_not_broker_path(
    tmp_path, monkeypatch
):
  from fastapi import FastAPI
  from fastapi.testclient import TestClient

  from multiverse.tool_server import harness_server as serve_harness
  from multiverse.tool_server.filesystem import prepare_agent_file_root

  root = prepare_agent_file_root(str(tmp_path / "scratch"))
  source = os.path.join(root, "photo.jpg")
  with open(source, "wb") as file:
    file.write(b"photo")
  namespace = {"DB": {"messages": []}}
  exec(
      "def send_file(media_path):\n"
      "  DB['messages'].append({'simulated_local_path': media_path})\n"
      "  return {'success': True}\n",
      namespace,
  )
  func = namespace["send_file"]
  spec = {
      "name": "send_file",
      "parameters": {
          "type": "object",
          "properties": {"media_path": {"type": "string"}},
          "required": ["media_path"],
      },
  }
  monkeypatch.setattr(serve_harness, "_AGENT_FILE_ROOT", root)
  app = FastAPI()
  serve_harness.register_tool_endpoints(
      app, "whatsup", {"send_file": {"func": func, "spec": spec}}
  )
  serve_harness.call_log.clear()
  try:
    response = TestClient(app).post(
        "/whatsup/send_file", json={"media_path": source}
    )
    assert response.status_code == 200, response.text
    assert namespace["DB"]["messages"] == [{"simulated_local_path": source}]
    assert serve_harness.call_log[-1]["args"] == {"media_path": source}
  finally:
    serve_harness.call_log.clear()


def test_rest_filesystem_rejection_keeps_attempted_arguments(
    tmp_path, monkeypatch
):
  """A rejected path remains visible in the trusted scoring trace."""
  from fastapi import FastAPI
  from fastapi.testclient import TestClient

  from multiverse.tool_server import harness_server as serve_harness

  spec = {
      "name": "upload_file",
      "parameters": {
          "type": "object",
          "properties": {"file_path": {"type": "string"}},
          "required": ["file_path"],
      },
  }
  func, received = _capturing_tool(spec)
  root = str(tmp_path / "scratch")
  os.makedirs(root)
  monkeypatch.setattr(serve_harness, "_AGENT_FILE_ROOT", root)
  app = FastAPI()
  serve_harness.register_tool_endpoints(
      app, "slick", {"upload_file": {"func": func, "spec": spec}}
  )
  serve_harness.call_log.clear()
  try:
    response = TestClient(app).post(
        "/slick/upload_file", json={"file_path": "/proc/1/environ"}
    )
    assert response.status_code == 200
    assert received == {}
    assert serve_harness.call_log[-1]["status"] == "error"
    assert serve_harness.call_log[-1]["args"] == {
        "file_path": "/proc/1/environ"
    }
  finally:
    serve_harness.call_log.clear()


def test_rest_download_then_upload_uses_shared_agent_file_root(
    tmp_path, monkeypatch
):
  """A MultiVerse-produced relative file remains usable by a later tool."""
  from fastapi import FastAPI
  from fastapi.testclient import TestClient

  from multiverse.tool_server import harness_server as serve_harness
  from multiverse.tool_server.filesystem import activate_agent_file_root

  monkeypatch.chdir(tmp_path)
  root = activate_agent_file_root(str(tmp_path / "scratch"))
  monkeypatch.setattr(serve_harness, "_AGENT_FILE_ROOT", root)
  received = {}

  def download_attachment():
    with open("Screenshot_20260210-0915.png", "wb") as file:
      file.write(b"screenshot")
    return {"downloaded": True}

  def create_file_or_folder(media_body):
    received["path"] = media_body["filePath"]
    with open(media_body["filePath"], "rb") as file:
      received["content"] = file.read()
    return {"created": True}

  download_spec = {
      "name": "download_attachment",
      "parameters": {"type": "object", "properties": {}},
  }
  upload_spec = {
      "name": "create_file_or_folder",
      "parameters": {
          "type": "object",
          "properties": {
              "media_body": {
                  "type": "object",
                  "properties": {"filePath": {"type": "string"}},
                  "required": ["filePath"],
              }
          },
          "required": ["media_body"],
      },
  }
  app = FastAPI()
  serve_harness.register_tool_endpoints(
      app,
      "zira",
      {
          "download_attachment": {
              "func": download_attachment,
              "spec": download_spec,
          }
      },
  )
  serve_harness.register_tool_endpoints(
      app,
      "gridwell_drive",
      {
          "create_file_or_folder": {
              "func": create_file_or_folder,
              "spec": upload_spec,
          }
      },
  )
  serve_harness.call_log.clear()
  try:
    client = TestClient(app)
    downloaded = client.post("/zira/download_attachment", json={})
    uploaded = client.post(
        "/gridwell_drive/create_file_or_folder",
        json={"media_body": {"filePath": "Screenshot_20260210-0915.png"}},
    )

    assert downloaded.status_code == 200, downloaded.text
    assert uploaded.status_code == 200, uploaded.text
    assert received["content"] == b"screenshot"
    assert received["path"] != os.path.join(
        root, "Screenshot_20260210-0915.png"
    )
    assert os.path.isfile(os.path.join(root, "Screenshot_20260210-0915.png"))
  finally:
    serve_harness.call_log.clear()


def test_rest_absolute_producer_output_is_rehomed_before_upload(
    tmp_path, monkeypatch
):
  """A trusted connector cache path becomes a per-sample scratch path."""
  from fastapi import FastAPI
  from fastapi.testclient import TestClient

  from multiverse.tool_server import filesystem as filesystem_policy
  from multiverse.tool_server import harness_server as serve_harness
  from multiverse.tool_server.filesystem import prepare_agent_file_root

  producer_root = tmp_path / "whatsup-cache"
  producer_root.mkdir()
  source = producer_root / "invoice.pdf"
  source.write_bytes(b"invoice")
  scratch = prepare_agent_file_root(str(tmp_path / "scratch"))
  monkeypatch.setattr(serve_harness, "_AGENT_FILE_ROOT", scratch)
  monkeypatch.setattr(
      filesystem_policy,
      "APPROVED_FILESYSTEM_RESULTS",
      {"/whatsup/download_media": (("/file_path", str(producer_root)),)},
  )
  received = {}

  def download_media():
    return {"success": True, "file_path": str(source)}

  def create_file_or_folder(media_body):
    received["execution_path"] = media_body["filePath"]
    with open(media_body["filePath"], "rb") as file:
      received["content"] = file.read()
    return {"created": True}

  download_spec = {
      "name": "download_media",
      "parameters": {"type": "object", "properties": {}},
  }
  upload_spec = {
      "name": "create_file_or_folder",
      "parameters": {
          "type": "object",
          "properties": {
              "media_body": {
                  "type": "object",
                  "properties": {"filePath": {"type": "string"}},
                  "required": ["filePath"],
              }
          },
          "required": ["media_body"],
      },
  }
  app = FastAPI()
  serve_harness.register_tool_endpoints(
      app,
      "whatsup",
      {"download_media": {"func": download_media, "spec": download_spec}},
  )
  serve_harness.register_tool_endpoints(
      app,
      "gridwell_drive",
      {
          "create_file_or_folder": {
              "func": create_file_or_folder,
              "spec": upload_spec,
          }
      },
  )
  serve_harness.call_log.clear()
  try:
    client = TestClient(app)
    downloaded = client.post("/whatsup/download_media", json={})
    returned_path = downloaded.json()["result"]["file_path"]
    uploaded = client.post(
        "/gridwell_drive/create_file_or_folder",
        json={"media_body": {"filePath": returned_path}},
    )

    assert downloaded.status_code == 200, downloaded.text
    assert downloaded.json()["status"] == "success"
    assert returned_path.startswith(scratch + "/.multiverse-download-")
    assert returned_path.endswith(".pdf")
    assert serve_harness.call_log[-2]["result"]["file_path"] == returned_path
    assert uploaded.status_code == 200, uploaded.text
    assert uploaded.json()["status"] == "success"
    assert received["content"] == b"invoice"
    assert received["execution_path"] != returned_path
    assert not os.path.exists(received["execution_path"])
    assert os.path.isfile(returned_path)
    assert serve_harness.call_log[-1]["args"] == {
        "media_body": {"filePath": returned_path}
    }
  finally:
    serve_harness.call_log.clear()


def test_rest_unsafe_producer_output_is_unscored_postprocessing_failure(
    tmp_path, monkeypatch
):
  from fastapi import FastAPI
  from fastapi.testclient import TestClient

  from multiverse.tool_server import filesystem as filesystem_policy
  from multiverse.tool_server import harness_server as serve_harness
  from multiverse.tool_server.filesystem import prepare_agent_file_root

  producer_root = tmp_path / "whatsup-cache"
  producer_root.mkdir()
  scratch = prepare_agent_file_root(str(tmp_path / "scratch"))
  monkeypatch.setattr(serve_harness, "_AGENT_FILE_ROOT", scratch)
  monkeypatch.setattr(
      filesystem_policy,
      "APPROVED_FILESYSTEM_RESULTS",
      {"/whatsup/download_media": (("/file_path", str(producer_root)),)},
  )

  def download_media():
    return {"success": True, "file_path": "/proc/1/environ"}

  spec = {
      "name": "download_media",
      "parameters": {"type": "object", "properties": {}},
  }
  app = FastAPI()
  serve_harness.register_tool_endpoints(
      app,
      "whatsup",
      {"download_media": {"func": download_media, "spec": spec}},
  )
  serve_harness.call_log.clear()
  try:
    response = TestClient(app).post("/whatsup/download_media", json={})

    assert response.status_code == 200
    assert response.json()["status"] == "error"
    assert "without a scoreable result" in response.json()["result"]
    assert serve_harness.call_log[-1]["status"] == "error"
    assert serve_harness.call_log[-1]["unresolved_failure"] == {
        "error_kind": "tool_postprocessing_failed",
        "phase": "tool_call",
    }
  finally:
    serve_harness.call_log.clear()


# --- Regression: OpenHands signature stripping on the MCP path ----------------


def _drive_mcp_call(all_tools, tool_full_name, arguments):
  """Build the MCP server and invoke its registered call_tool handler.

  create_mcp_server doesn't return the underlying mcp Server, so we capture
  the instance by subclassing it for the duration of the call, then reach the
  CallToolRequest handler and await it directly."""
  import asyncio

  import mcp.server as mcp_server_mod
  import mcp.types as mcp_types

  from multiverse.tool_server import harness_server as serve_harness

  captured = {}
  real_server = mcp_server_mod.Server

  class _CapturingServer(real_server):

    def __init__(self, *a, **k):
      super().__init__(*a, **k)
      captured["server"] = self

  mcp_server_mod.Server = _CapturingServer
  try:
    serve_harness.create_mcp_server(all_tools, port=0)
    handler = captured["server"].request_handlers[mcp_types.CallToolRequest]
    req = mcp_types.CallToolRequest(
        method="tools/call",
        params=mcp_types.CallToolRequestParams(
            name=tool_full_name, arguments=arguments
        ),
    )
    return asyncio.run(handler(req))
  finally:
    mcp_server_mod.Server = real_server


# --- Regression: zero-arg tools (schema without `properties`) on REST --------


def test_zero_arg_tool_callable_over_rest():
  """A tool whose schema has no `properties` gets json_schema_to_pydantic's
  Dict[str, Any] fallback — a plain dict with neither model_dump nor .dict().
  The handler must accept it instead of 500ing on AttributeError (which
  would break every zero-arg tool on the REST path)."""
  from fastapi import FastAPI
  from fastapi.testclient import TestClient

  from multiverse.tool_server.harness_server import register_tool_endpoints

  def list_everything():
    return {"items": [1, 2, 3]}

  spec = {
      "name": "list_everything",
      "description": "d",
      "parameters": {"type": "object"},
  }
  app = FastAPI()
  register_tool_endpoints(
      app, "demo", {"list_everything": {"func": list_everything, "spec": spec}}
  )
  client = TestClient(app)

  resp = client.post("/demo/list_everything", json={})
  assert resp.status_code == 200, resp.text
  assert resp.json()["result"] == {"items": [1, 2, 3]}


def test_missing_parameters_key_also_callable_over_rest():
  from fastapi import FastAPI
  from fastapi.testclient import TestClient

  from multiverse.tool_server.harness_server import register_tool_endpoints

  def ping():
    return "pong"

  spec = {"name": "ping", "description": "d"}
  app = FastAPI()
  register_tool_endpoints(app, "demo", {"ping": {"func": ping, "spec": spec}})
  client = TestClient(app)

  resp = client.post("/demo/ping", json={})
  assert resp.status_code == 200, resp.text
  assert resp.json()["result"] == "pong"


def _openclaw_evidence_headers():
  return {
      "X-MultiVerse-Run-Id": "runner-123",
      "X-MultiVerse-Sample-Id": "sample-456",
      "X-MultiVerse-Session-Id": "multiverse-task-abcdef",
      "X-MultiVerse-Turn-Id": "call-native-1",
      "X-MultiVerse-Gate-Instance-Id": "1" * 32,
      "X-MultiVerse-OpenClaw-Lease-Id": "2" * 32,
      "X-MultiVerse-OpenClaw-Native-Call-Id": "call-native-1",
      "X-MultiVerse-Gate-Call-Id": "3" * 32,
  }


def test_openclaw_rest_call_requires_and_logs_complete_gate_evidence(
    monkeypatch,
):
  from fastapi import FastAPI
  from fastapi.testclient import TestClient

  from multiverse.tool_server import harness_server as serve_harness

  def ping():
    return "pong"

  monkeypatch.setattr(serve_harness, "HARNESS_TYPE", "openclaw")
  app = FastAPI()
  serve_harness.register_tool_endpoints(
      app,
      "demo",
      {
          "ping": {
              "func": ping,
              "spec": {"name": "ping", "parameters": {}},
          }
      },
  )
  client = TestClient(app)
  serve_harness.call_log.clear()
  try:
    missing = client.post("/demo/ping", json={})
    assert missing.status_code == 403
    assert serve_harness.call_log == []

    response = client.post(
        "/demo/ping", json={}, headers=_openclaw_evidence_headers()
    )
    assert response.status_code == 200
    assert serve_harness.call_log[-1]["gate_evidence"] == {
        "run_id": "runner-123",
        "sample_id": "sample-456",
        "session_id": "multiverse-task-abcdef",
        "turn_id": "call-native-1",
        "gate_instance_id": "1" * 32,
        "lease_id": "2" * 32,
        "native_call_id": "call-native-1",
        "gate_call_id": "3" * 32,
    }
  finally:
    serve_harness.call_log.clear()


def test_multiverse_admission_waits_for_started_call_and_then_seals():
  import threading
  import time

  from fastapi import HTTPException

  from multiverse.tool_server.trust import ToolCallAdmission

  admission = ToolCallAdmission(enabled=True)
  call_id = "a" * 32
  assert admission.begin({"gate_call_id": call_id}) == call_id
  result = {}

  def seal():
    result.update(admission.seal(timeout_seconds=1))

  thread = threading.Thread(target=seal)
  thread.start()
  deadline = time.monotonic() + 1
  while admission.snapshot()["state"] != "sealing":
    assert time.monotonic() < deadline
    time.sleep(0.001)

  with pytest.raises(HTTPException) as rejected:
    admission.begin({"gate_call_id": "b" * 32})
  assert rejected.value.status_code == 409

  admission.complete(call_id)
  thread.join(timeout=1)
  assert not thread.is_alive()
  assert result["state"] == "sealed"
  assert result["started_call_count"] == 1
  assert result["completed_call_count"] == 1
  assert result["started_call_digest"] == result["completed_call_digest"]


def test_multiverse_admission_timeout_stays_fail_closed():
  from fastapi import HTTPException

  from multiverse.tool_server.trust import ToolCallAdmission

  admission = ToolCallAdmission(enabled=True)
  call_id = "a" * 32
  admission.begin({"gate_call_id": call_id})

  timed_out = admission.seal(timeout_seconds=0.001)
  assert timed_out["state"] == "sealing"
  assert timed_out["active_call_count"] == 1
  with pytest.raises(HTTPException):
    admission.begin({"gate_call_id": "b" * 32})

  admission.complete(call_id)
  sealed = admission.seal(timeout_seconds=0.1)
  assert sealed["state"] == "sealed"
  assert sealed["active_call_count"] == 0


def test_openclaw_gate_evidence_rejects_duplicate_and_mismatched_ids():
  from starlette.requests import Request

  from multiverse.tool_server.trust import openclaw_request_evidence

  raw_headers = [
      (name.lower().encode("ascii"), value.encode("ascii"))
      for name, value in _openclaw_evidence_headers().items()
  ]
  duplicate = Request({
      "type": "http",
      "headers": raw_headers + [(b"x-multiverse-gate-call-id", b"4" * 32)],
  })
  with pytest.raises(Exception) as duplicate_error:
    openclaw_request_evidence(duplicate, harness_type="openclaw")
  assert duplicate_error.value.status_code == 403

  mismatched_headers = list(raw_headers)
  mismatched_headers = [
      (name, b"different-native-call")
      if name == b"x-multiverse-openclaw-native-call-id"
      else (name, value)
      for name, value in mismatched_headers
  ]
  mismatched = Request({"type": "http", "headers": mismatched_headers})
  with pytest.raises(Exception) as mismatched_error:
    openclaw_request_evidence(mismatched, harness_type="openclaw")
  assert mismatched_error.value.status_code == 403


def test_other_harness_rejects_spoofed_openclaw_gate_headers():
  from starlette.requests import Request

  from multiverse.tool_server.trust import openclaw_request_evidence

  request = Request({
      "type": "http",
      "headers": [
          (name.lower().encode("ascii"), value.encode("ascii"))
          for name, value in _openclaw_evidence_headers().items()
      ],
  })
  with pytest.raises(Exception) as error:
    openclaw_request_evidence(request, harness_type="hermes")
  assert error.value.status_code == 403


def test_runtime_sample_is_deleted_before_db_initialization(
    monkeypatch, tmp_path
):
  import json

  from multiverse.tool_server import harness_server as serve_harness

  monkeypatch.setenv("MULTIVERSE_SIMULATION_LOCAL_DATETIME", "prior-sample")

  sample_path = tmp_path / "runtime-sample.json"
  sample_path.write_text(
      json.dumps({
          "user_simulation_metadata": {
              "global_context_variables": (
                  "/// CURRENT DATETIME ///\n2026-02-22T05:46:00+13:00"
              )
          },
          "environment_config": {
              "available_services": [{"connector": "gridwell_mail"}],
              "initialization": {"setup_code": "seed()"},
          },
      }),
      encoding="utf-8",
  )

  def assert_deleted_before_init(_code, _api_root):
    assert not sample_path.exists()
    assert os.environ["MULTIVERSE_SIMULATION_LOCAL_DATETIME"] == (
        "2026-02-22T05:46:00+13:00"
    )

  monkeypatch.setattr(serve_harness, "run_db_init", assert_deleted_before_init)
  monkeypatch.setattr(serve_harness, "discover_tools", lambda *_args: {})

  serve_harness.init_sample(
      str(sample_path), str(tmp_path), delete_after_load=True
  )

  assert not sample_path.exists()


def test_runtime_projection_preserves_only_validated_clock_context(
    monkeypatch, tmp_path
):
  import shutil

  from multiverse.harnesses.common.lifecycle import _write_harness_runtime_sample
  from multiverse.tool_server import harness_server as serve_harness

  source_path = tmp_path / "canonical-sample.json"
  source_path.write_text(
      json.dumps({
          "user_simulation_metadata": {
              "global_context_variables": (
                  "private-context-must-not-cross-boundary\n"
                  "/// CURRENT DATETIME ///\n"
                  "2026-02-22T05:46:00+13:00"
              )
          },
          "environment_config": {
              "available_services": [{"connector": "gridwell_mail"}],
              "initialization": {"setup_code": "seed()"},
          },
          "gold_trajectories": ["gold-must-not-cross-boundary"],
      }),
      encoding="utf-8",
  )
  runtime_dir, runtime_path = _write_harness_runtime_sample(str(source_path))

  try:
    payload = Path(runtime_path).read_text(encoding="utf-8")
    assert "2026-02-22T05:46:00+13:00" in payload
    assert "private-context-must-not-cross-boundary" not in payload
    assert "gold-must-not-cross-boundary" not in payload

    def assert_projected_value_before_init(_code, _api_root):
      assert not Path(runtime_path).exists()
      assert os.environ["MULTIVERSE_SIMULATION_LOCAL_DATETIME"] == (
          "2026-02-22T05:46:00+13:00"
      )

    monkeypatch.setattr(
        serve_harness, "run_db_init", assert_projected_value_before_init
    )
    monkeypatch.setattr(serve_harness, "discover_tools", lambda *_args: {})
    serve_harness.init_sample(
        runtime_path, str(tmp_path), delete_after_load=True
    )
  finally:
    shutil.rmtree(runtime_dir, ignore_errors=True)


def test_bootstrap_secret_is_consumed_and_unlinked(tmp_path):
  from multiverse.tool_server import harness_server as serve_harness

  secret_path = tmp_path / "control.key"
  secret_path.write_text("a" * 32, encoding="utf-8")

  value = serve_harness._consume_bootstrap_secret(
      str(secret_path), label="control"
  )

  assert value == "a" * 32
  assert not secret_path.exists()


def test_setup_api_path_does_not_install_tool_internal_provider_keys(
    monkeypatch,
):
  from multiverse.tool_server import harness_server as serve_harness

  monkeypatch.setattr(serve_harness.sys, "path", [])
  monkeypatch.delenv("GEMINI_API_KEY", raising=False)
  monkeypatch.delenv("GOOGLE_API_KEY", raising=False)

  serve_harness.setup_api_sys_path("/content/APIs")

  assert "GEMINI_API_KEY" not in os.environ
  assert "GOOGLE_API_KEY" not in os.environ


def test_rest_call_log_carries_structured_provider_failure(monkeypatch):
  from fastapi import FastAPI
  from fastapi.testclient import TestClient

  from multiverse.tool_server import harness_server as serve_harness

  AuthenticationError = type(
      "AuthenticationError",
      (Exception,),
      {"__module__": "google.genai.errors"},
  )
  provider_error = AuthenticationError(
      "SECRET_SENTINEL provider-specific detail"
  )
  provider_error.status_code = 401

  def provider_backed_tool():
    raise provider_error

  spec = {
      "description": "provider-backed tool",
      "parameters": {"type": "object", "properties": {}},
  }
  app = FastAPI()
  serve_harness.register_tool_endpoints(
      app,
      "device_actions",
      {"open_app": {"func": provider_backed_tool, "spec": spec}},
  )
  serve_harness.call_log.clear()
  try:
    response = TestClient(app).post("/device_actions/open_app", json={})
    assert response.status_code == 200
    assert response.json()["status"] == "error"
    assert "SECRET_SENTINEL" not in response.text
    assert serve_harness.call_log[-1]["failure_disposition"] == {
        "disposition": "setup_infra",
        "error_kind": "authentication",
        "provider": "google",
        "http_status": 401,
        "phase": "tool_call",
    }
    assert "SECRET_SENTINEL" not in serve_harness.call_log[-1]["error"]
  finally:
    serve_harness.call_log.clear()


def test_rest_call_log_carries_unclassified_provider_failure_opaquely():
  from fastapi import FastAPI
  from fastapi.testclient import TestClient

  from multiverse.tool_server import harness_server as serve_harness

  ProviderError = type(
      "ProviderError", (RuntimeError,), {"__module__": "google.genai.errors"}
  )
  provider_error = ProviderError("SECRET_SENTINEL must not reach the model")
  provider_error.status_code = 400

  def provider_backed_tool():
    raise provider_error

  spec = {
      "description": "provider-backed tool",
      "parameters": {"type": "object", "properties": {}},
  }
  app = FastAPI()
  serve_harness.register_tool_endpoints(
      app,
      "device_actions",
      {"open_app": {"func": provider_backed_tool, "spec": spec}},
  )
  serve_harness.call_log.clear()
  try:
    response = TestClient(app).post("/device_actions/open_app", json={})
    assert response.status_code == 200
    assert response.json()["status"] == "error"
    assert "SECRET_SENTINEL" not in response.text
    assert serve_harness.call_log[-1]["unresolved_failure"] == {
        "error_kind": "tool_provider_unclassified",
        "provider": "google",
        "http_status": 400,
        "phase": "tool_call",
    }
    assert "failure_disposition" not in serve_harness.call_log[-1]
    assert "SECRET_SENTINEL" not in serve_harness.call_log[-1]["error"]
  finally:
    serve_harness.call_log.clear()


def test_mcp_call_log_carries_typed_unresolved_failure_opaquely():
  from multiverse.exceptions import HarnessInternalError
  from multiverse.tool_server import harness_server as serve_harness

  error = HarnessInternalError(
      harness="tool_connector", error_kind="connector_protocol"
  )

  def broken_tool():
    raise error

  broken_tool.spec = {
      "description": "broken",
      "parameters": {"type": "object", "properties": {}},
  }
  all_tools = {
      "device_actions": {
          "open_app": {"func": broken_tool, "spec": broken_tool.spec}
      }
  }
  serve_harness.call_log.clear()
  try:
    result = _drive_mcp_call(all_tools, "device_actions_open_app", {})
    text = result.root.content[0].text
    assert "connector_protocol" not in text
    assert serve_harness.call_log[-1]["unresolved_failure"] == {
        "error_kind": "connector_protocol",
        "phase": "tool_connector_harness",
    }
  finally:
    serve_harness.call_log.clear()


def _openclaw_test_headers(gate_call_id):
  native_call_id = "native-call-1"
  return {
      "X-MultiVerse-Run-Id": "run-1",
      "X-MultiVerse-Sample-Id": "sample-1",
      "X-MultiVerse-Session-Id": "session-1",
      "X-MultiVerse-Turn-Id": native_call_id,
      "X-MultiVerse-Gate-Instance-Id": "a" * 32,
      "X-MultiVerse-OpenClaw-Lease-Id": "b" * 32,
      "X-MultiVerse-OpenClaw-Native-Call-Id": native_call_id,
      "X-MultiVerse-Gate-Call-Id": gate_call_id,
  }


def test_openclaw_response_header_confirms_trusted_call_log(monkeypatch):
  from fastapi.testclient import TestClient

  from multiverse.tool_server import harness_server as serve_harness
  from multiverse.tool_server.trust import ToolCallAdmission

  spec = {
      "description": "list contacts",
      "parameters": {
          "type": "object",
          "properties": {"q": {"type": "string"}},
          "required": ["q"],
      },
  }
  monkeypatch.setattr(serve_harness, "HARNESS_TYPE", "openclaw")
  app = serve_harness.create_app(
      "",
      "",
      modules=["contacts"],
      all_tools={
          "contacts": {
              "list_contacts": {
                  "func": lambda q: {"query": q},
                  "spec": spec,
              }
          }
      },
      include_control=False,
      tool_call_admission=ToolCallAdmission(enabled=True),
  )
  gate_call_id = "c" * 32
  serve_harness.call_log.clear()
  try:
    response = TestClient(app).post(
        "/contacts/list_contacts",
        json={"q": "Ada"},
        headers=_openclaw_test_headers(gate_call_id),
    )

    assert response.status_code == 200
    assert response.headers["X-MultiVerse-Call-Admission"] == "recorded"
    assert "_multiverse_gate_call_id" not in response.json()
    assert (
        serve_harness.call_log[-1]["gate_evidence"]["gate_call_id"]
        == gate_call_id
    )
  finally:
    serve_harness.call_log.clear()


def test_openclaw_validation_rejection_has_explicit_admission_header(
    monkeypatch,
):
  from fastapi.testclient import TestClient

  from multiverse.tool_server import harness_server as serve_harness
  from multiverse.tool_server.trust import ToolCallAdmission

  spec = {
      "description": "list contacts",
      "parameters": {
          "type": "object",
          "properties": {"q": {"type": "string"}},
          "required": ["q"],
      },
  }
  monkeypatch.setattr(serve_harness, "HARNESS_TYPE", "openclaw")
  app = serve_harness.create_app(
      "",
      "",
      modules=["contacts"],
      all_tools={
          "contacts": {
              "list_contacts": {
                  "func": lambda q: {"query": q},
                  "spec": spec,
              }
          }
      },
      include_control=False,
      tool_call_admission=ToolCallAdmission(enabled=True),
  )
  serve_harness.call_log.clear()
  try:
    response = TestClient(app).post(
        "/contacts/list_contacts",
        json={},
        headers=_openclaw_test_headers("d" * 32),
    )

    assert response.status_code == 422
    assert response.headers["X-MultiVerse-Call-Admission"] == "rejected"
    assert serve_harness.call_log == []
  finally:
    serve_harness.call_log.clear()


# --- Regression: call_log stores call-time snapshots, not live references ----


def test_log_call_snapshots_args_and_result():
  """Tool implementations commonly return dicts aliasing the live in-memory
  DB; a later in-place mutation must not retroactively rewrite the already-
  logged entry (the verifier would see end-state values instead of call-time
  values)."""
  from multiverse.tool_server.trust import call_log
  from multiverse.tool_server.trust import log_call

  call_log.clear()
  try:
    live = {"subject": "draft v1", "labels": ["inbox"]}
    log_call(
        tool_name="gridwell_mail_get_message",
        toolset="gridwell_mail",
        function="get_message",
        args={"id": "m1", "payload": live},
        result=live,
        status="success",
    )
    live["subject"] = "draft v2 (edited later)"
    live["labels"].append("sent")

    entry = call_log[-1]
    assert entry["result"]["subject"] == "draft v1"
    assert entry["result"]["labels"] == ["inbox"]
    assert entry["args"]["payload"]["subject"] == "draft v1"
  finally:
    call_log.clear()


# --- Control-plane separation (--control-port) --------------------------------


def test_agent_facing_app_has_no_control_surface():
  """With the split, the agent-facing app must expose neither /_control/*
  nor the OpenAPI docs that would let the agent enumerate them."""
  from fastapi.testclient import TestClient

  from multiverse.tool_server.harness_server import create_app

  app = create_app(
      "unused.json", "unused", modules=[], all_tools={}, include_control=False
  )
  paths = [getattr(r, "path", "") for r in app.routes]
  assert not any(p.startswith("/_control") for p in paths), paths
  client = TestClient(app)
  assert client.get("/openapi.json").status_code == 404
  assert client.get("/docs").status_code == 404


def test_control_app_requires_token_except_health():
  from fastapi.testclient import TestClient

  from multiverse.tool_server.harness_server import create_control_app

  app = create_control_app(modules=[], all_tools={}, token="sekrit")
  client = TestClient(app)

  # health is the runner's readiness probe — token-exempt
  assert client.get("/_control/health").status_code == 200
  # everything else requires the token
  assert client.get("/_control/call_log").status_code == 401
  assert (
      client.get(
          "/_control/call_log", headers={"X-Control-Token": "wrong"}
      ).status_code
      == 401
  )
  assert (
      client.get(
          "/_control/call_log", headers={"X-Control-Token": "sekrit"}
      ).status_code
      == 200
  )


def test_control_app_without_token_is_open():
  """Dev mode: no CONTROL_TOKEN set -> no auth (matches single-app mode,
  which multiverse harness_serve uses)."""
  from fastapi.testclient import TestClient

  from multiverse.tool_server.harness_server import create_control_app

  app = create_control_app(modules=[], all_tools={}, token=None)
  client = TestClient(app)
  assert client.get("/_control/call_log").status_code == 200


def test_control_call_log_delete_acknowledges_and_proves_empty_log():
  """The per-turn reset contract has an exact producer-owned acknowledgement."""
  from fastapi.testclient import TestClient

  from multiverse.tool_server.harness_server import create_control_app
  from multiverse.tool_server.trust import call_log

  app = create_control_app(modules=[], all_tools={}, token="sekrit")
  client = TestClient(app)
  headers = {"X-Control-Token": "sekrit"}
  call_log.append({"id": "stale-call"})
  try:
    response = client.delete("/_control/call_log", headers=headers)
    assert response.status_code == 200
    assert response.json() == {"status": "cleared"}

    snapshot = client.get("/_control/call_log", headers=headers)
    assert snapshot.status_code == 200
    assert snapshot.json() == {"calls": [], "count": 0}
  finally:
    call_log.clear()


# --- Regression: MCP preserves unknown kwargs for canonical validation ------


def test_mcp_preserves_unknown_kwargs_for_canonical_validation():
  """The MCP coercion shim must not silently erase undeclared arguments.

  The connector is the validation authority. It may reject an unknown field,
  accept it through an extensible input model, or raise an ordinary TypeError;
  deleting the field in transport can instead turn an invalid filtered request
  into a valid unfiltered one.
  """
  spec = {
      "description": "fake",
      "parameters": {
          "type": "object",
          "properties": {"q": {"type": "string"}},
      },
  }
  func, received = _capturing_tool(spec)
  all_tools = {
      "gridwell_drive": {"list_user_files": {"func": func, "spec": spec}}
  }

  # q is declared; limit is undeclared but must remain visible to the tool.
  from multiverse.tool_server import harness_server as serve_harness

  serve_harness.call_log.clear()
  try:
    _drive_mcp_call(
        all_tools,
        "gridwell_drive_list_user_files",
        {"q": "report", "limit": 10},
    )

    assert received == {"q": "report", "limit": 10}
    assert serve_harness.call_log[-1]["args"] == {
        "q": "report",
        "limit": 10,
    }
    assert serve_harness.call_log[-1]["request_args"] == {
        "q": "report",
        "limit": 10,
    }
  finally:
    serve_harness.call_log.clear()


def test_mcp_rejects_multiverse_host_file_read(monkeypatch, tmp_path):
  from multiverse.tool_server import harness_server as serve_harness

  spec = {
      "description": "upload",
      "parameters": {
          "type": "object",
          "properties": {"file_path": {"type": "string"}},
          "required": ["file_path"],
      },
  }
  func, received = _capturing_tool(spec)
  monkeypatch.setattr(
      serve_harness, "_AGENT_FILE_ROOT", str(tmp_path / "scratch")
  )
  os.makedirs(serve_harness._AGENT_FILE_ROOT)
  serve_harness.call_log.clear()

  result = _drive_mcp_call(
      {"slick": {"upload_file": {"func": func, "spec": spec}}},
      "slick_upload_file",
      {"file_path": "/proc/1/environ"},
  )

  assert received == {}
  assert "scratch root" in result.root.content[0].text
  assert serve_harness.call_log[-1]["status"] == "error"
  assert serve_harness.call_log[-1]["args"] == {"file_path": "/proc/1/environ"}
  assert serve_harness.call_log[-1]["request_args"] == {
      "file_path": "/proc/1/environ"
  }


def test_mcp_brokers_relative_file_from_scratch(monkeypatch, tmp_path):
  from multiverse.tool_server import harness_server as serve_harness

  spec = {
      "description": "upload",
      "parameters": {
          "type": "object",
          "properties": {"file_path": {"type": "string"}},
          "required": ["file_path"],
      },
  }
  func, received = _capturing_tool(spec)
  scratch = str(tmp_path / "scratch")
  os.makedirs(scratch)
  with open(os.path.join(scratch, "report.txt"), "wb") as file:
    file.write(b"report")
  monkeypatch.setattr(serve_harness, "_AGENT_FILE_ROOT", scratch)
  serve_harness.call_log.clear()

  try:
    _drive_mcp_call(
        {"slick": {"upload_file": {"func": func, "spec": spec}}},
        "slick_upload_file",
        {"file_path": "report.txt"},
    )

    assert received["file_path"] != os.path.join(scratch, "report.txt")
    assert not os.path.exists(received["file_path"])
    assert serve_harness.call_log[-1]["args"] == {
        "file_path": os.path.join(scratch, "report.txt")
    }
  finally:
    serve_harness.call_log.clear()


def test_mcp_absolute_producer_output_is_rehomed_before_upload(
    monkeypatch, tmp_path
):
  from multiverse.tool_server import filesystem as filesystem_policy
  from multiverse.tool_server import harness_server as serve_harness
  from multiverse.tool_server.filesystem import prepare_agent_file_root

  producer_root = tmp_path / "whatsup-cache"
  producer_root.mkdir()
  source = producer_root / "recording.ogg"
  source.write_bytes(b"recording")
  scratch = prepare_agent_file_root(str(tmp_path / "scratch"))
  monkeypatch.setattr(serve_harness, "_AGENT_FILE_ROOT", scratch)
  monkeypatch.setattr(
      filesystem_policy,
      "APPROVED_FILESYSTEM_RESULTS",
      {"/whatsup/download_media": (("/file_path", str(producer_root)),)},
  )
  received = {}

  def download_media():
    return {"success": True, "file_path": str(source)}

  def create_file_or_folder(media_body):
    received["execution_path"] = media_body["filePath"]
    with open(media_body["filePath"], "rb") as file:
      received["content"] = file.read()
    return {"created": True}

  download_spec = {
      "description": "download",
      "parameters": {"type": "object", "properties": {}},
  }
  upload_spec = {
      "description": "upload",
      "parameters": {
          "type": "object",
          "properties": {
              "media_body": {
                  "type": "object",
                  "properties": {"filePath": {"type": "string"}},
                  "required": ["filePath"],
              }
          },
          "required": ["media_body"],
      },
  }
  serve_harness.call_log.clear()
  try:
    downloaded = _drive_mcp_call(
        {
            "whatsup": {
                "download_media": {
                    "func": download_media,
                    "spec": download_spec,
                }
            }
        },
        "whatsup_download_media",
        {},
    )
    returned = json.loads(downloaded.root.content[0].text)
    returned_path = returned["file_path"]
    uploaded = _drive_mcp_call(
        {
            "gridwell_drive": {
                "create_file_or_folder": {
                    "func": create_file_or_folder,
                    "spec": upload_spec,
                }
            }
        },
        "gridwell_drive_create_file_or_folder",
        {"media_body": {"filePath": returned_path}},
    )

    assert returned_path.startswith(scratch + "/.multiverse-download-")
    assert returned_path.endswith(".ogg")
    assert json.loads(uploaded.root.content[0].text) == {"created": True}
    assert received["content"] == b"recording"
    assert received["execution_path"] != returned_path
    assert not os.path.exists(received["execution_path"])
    assert serve_harness.call_log[-2]["result"]["file_path"] == returned_path
    assert serve_harness.call_log[-1]["args"] == {
        "media_body": {"filePath": returned_path}
    }
  finally:
    serve_harness.call_log.clear()


def test_mcp_unsafe_producer_output_is_unscored_postprocessing_failure(
    monkeypatch, tmp_path
):
  from multiverse.tool_server import filesystem as filesystem_policy
  from multiverse.tool_server import harness_server as serve_harness
  from multiverse.tool_server.filesystem import prepare_agent_file_root

  producer_root = tmp_path / "whatsup-cache"
  producer_root.mkdir()
  scratch = prepare_agent_file_root(str(tmp_path / "scratch"))
  monkeypatch.setattr(serve_harness, "_AGENT_FILE_ROOT", scratch)
  monkeypatch.setattr(
      filesystem_policy,
      "APPROVED_FILESYSTEM_RESULTS",
      {"/whatsup/download_media": (("/file_path", str(producer_root)),)},
  )

  def download_media():
    return {"success": True, "file_path": "/proc/1/environ"}

  spec = {
      "description": "download",
      "parameters": {"type": "object", "properties": {}},
  }
  serve_harness.call_log.clear()
  try:
    response = _drive_mcp_call(
        {
            "whatsup": {
                "download_media": {
                    "func": download_media,
                    "spec": spec,
                }
            }
        },
        "whatsup_download_media",
        {},
    )

    assert "without a scoreable result" in response.root.content[0].text
    assert serve_harness.call_log[-1]["status"] == "error"
    assert serve_harness.call_log[-1]["unresolved_failure"] == {
        "error_kind": "tool_postprocessing_failed",
        "phase": "tool_call",
    }
    assert "/proc/1/environ" not in response.root.content[0].text
    assert "/proc/1/environ" not in serve_harness.call_log[-1]["error"]
  finally:
    serve_harness.call_log.clear()


def test_mcp_media_tool_persists_semantic_not_broker_path(
    monkeypatch, tmp_path
):
  from multiverse.tool_server import harness_server as serve_harness

  scratch = str(tmp_path / "scratch")
  os.makedirs(scratch)
  source = os.path.join(scratch, "photo.jpg")
  with open(source, "wb") as file:
    file.write(b"photo")
  namespace = {"DB": {"messages": []}}
  exec(
      "def send_file(media_path):\n"
      "  DB['messages'].append({'simulated_local_path': media_path})\n"
      "  return {'success': True}\n",
      namespace,
  )
  spec = {
      "description": "send file",
      "parameters": {
          "type": "object",
          "properties": {"media_path": {"type": "string"}},
          "required": ["media_path"],
      },
  }
  monkeypatch.setattr(serve_harness, "_AGENT_FILE_ROOT", scratch)
  serve_harness.call_log.clear()
  try:
    _drive_mcp_call(
        {
            "whatsup": {
                "send_file": {"func": namespace["send_file"], "spec": spec}
            }
        },
        "whatsup_send_file",
        {"media_path": source},
    )
    assert namespace["DB"]["messages"] == [{"simulated_local_path": source}]
    assert serve_harness.call_log[-1]["args"] == {"media_path": source}
  finally:
    serve_harness.call_log.clear()


# --- Regression: agent-facing app keeps the /discover API surface ------------


def test_split_agent_app_keeps_discovery_endpoints():
  """Discovery remains available on the agent app after control-plane splitting.
  OpenClaw uses the discovery endpoint to learn the toolset, so restricting
  it to the control app would prevent normal agent tool discovery."""
  from multiverse.tool_server.harness_server import create_app

  app = create_app("x", "x", modules=[], all_tools={}, include_control=False)
  paths = [getattr(r, "path", "") for r in app.routes]
  assert any(p.startswith("/discover") for p in paths), paths
  # but the sensitive control surface is absent
  assert not any(p.startswith("/_control") for p in paths), paths


def test_surface_owner_preserves_discovery_and_schema_wire_shapes():
  from fastapi import FastAPI
  from fastapi.testclient import TestClient

  from multiverse.tool_server.surface import register_discovery_endpoints
  from multiverse.tool_server.surface import register_schema_endpoints

  spec = {
      "description": "Find a report.",
      "parameters": {
          "type": "object",
          "properties": {
              "query": {
                  "type": "string",
                  "nullable": True,
                  "default": None,
              }
          },
      },
  }
  all_tools = {"demo": {"search": {"func": lambda **_: None, "spec": spec}}}
  app = FastAPI()
  register_discovery_endpoints(app, all_tools)
  register_schema_endpoints(app, all_tools, gemini_safe=False)
  client = TestClient(app)

  exact_payload = {
      "toolset": "demo",
      "tool": {
          "name": "search",
          "full_name": "demo_search",
          "description": "Find a report.",
          "endpoint": "POST /demo/search",
          "parameters": spec["parameters"],
      },
  }
  exact_text = json.dumps(
      exact_payload,
      ensure_ascii=False,
      allow_nan=False,
      separators=(",", ":"),
  )
  assert client.get("/discover").json() == {
      "apis": [{"name": "demo", "tools_count": 1, "tools": ["search"]}],
      "total_toolsets": 1,
      "total_tools": 1,
      "exact_tool_discovery": {
          "version": 1,
          "max_response_path": "/discover/demo/search",
          "max_response_chars": len(exact_text.encode("utf-16-le")) // 2,
      },
  }
  assert client.get("/discover/demo").json() == {
      "toolset": "demo",
      "tools": [{
          "name": "search",
          "full_name": "demo_search",
          "description": "Find a report.",
          "endpoint": "POST /demo/search",
          "parameters": spec["parameters"],
      }],
      "count": 1,
  }
  assert client.get("/discover/demo/search").json() == exact_payload
  assert client.get("/discover/demo/missing").status_code == 404
  assert client.get("/discover/missing/search").status_code == 404
  assert client.get("/_control/tools").json() == {
      "tools": [{
          "type": "function",
          "function": {
              "name": "demo_search",
              "description": "Find a report.",
              "parameters": spec["parameters"],
          },
      }],
      "count": 1,
  }
  assert client.get("/_control/tools/mcp").json() == {
      "tools": [{
          "name": "demo_search",
          "description": "Find a report.",
          "inputSchema": {
              "type": "object",
              "properties": {"query": {"type": ["null", "string"]}},
          },
      }]
  }


def test_discovery_snapshot_is_frozen_and_empty_registry_is_well_formed():
  from fastapi import FastAPI
  from fastapi.testclient import TestClient

  from multiverse.tool_server.surface import register_discovery_endpoints

  spec = {
      "description": "Before",
      "parameters": {"type": "object", "properties": {}},
  }
  tools = {"demo": {"search": {"func": lambda **_: None, "spec": spec}}}
  app = FastAPI()
  register_discovery_endpoints(app, tools)
  client = TestClient(app)
  before_root = client.get("/discover").json()
  before_exact = client.get("/discover/demo/search").json()

  spec["description"] = "After"
  spec["parameters"]["properties"]["late"] = {"type": "string"}
  tools["demo"].clear()

  assert client.get("/discover").json() == before_root
  assert client.get("/discover/demo/search").json() == before_exact

  empty_app = FastAPI()
  register_discovery_endpoints(empty_app, {})
  assert TestClient(empty_app).get("/discover").json() == {
      "apis": [],
      "total_toolsets": 0,
      "total_tools": 0,
      "exact_tool_discovery": {
          "version": 1,
          "max_response_path": None,
          "max_response_chars": 0,
      },
  }


def test_exact_tool_discovery_avoids_whole_toolset_output_truncation():
  from fastapi import FastAPI
  from fastapi.testclient import TestClient
  from multiverse_cli.release import APPROVED_TOOL_VERSION

  from multiverse.tool_server.surface import register_discovery_endpoints

  schema_path = Path(resolve_api_runtime_root()) / "Schemas/gridwell_mail.json"
  committed_tools = json.loads(schema_path.read_text(encoding="utf-8"))
  all_tools = {
      "gridwell_mail": {
          item["name"]: {
              "func": lambda **_: None,
              "spec": {
                  "description": item.get("description", ""),
                  "parameters": item.get("parameters", {}),
              },
          }
          for item in committed_tools
      }
  }
  app = FastAPI()
  register_discovery_endpoints(app, all_tools)
  client = TestClient(app)

  whole_toolset = client.get("/discover/gridwell_mail")
  exact_tool = client.get("/discover/gridwell_mail/list_messages")

  assert len(whole_toolset.content) > 16_000
  assert len(exact_tool.content) < 16_000
  exact_record = exact_tool.json()["tool"]
  whole_record = next(
      item
      for item in whole_toolset.json()["tools"]
      if item["name"] == "list_messages"
  )
  assert exact_record == whole_record
  assert "max_results" in exact_record["parameters"]["properties"]
  assert "pageSize" not in exact_record["parameters"]["properties"]


def test_approved_single_tool_discovery_records_fit_openclaw_cap():
  from multiverse_cli.release import APPROVED_TOOL_VERSION

  from multiverse.harnesses.openclaw.backend import _OPENCLAW_TOOL_RESULT_MAX_CHARS
  from multiverse.harnesses.openclaw.policy import openclaw_string_units

  schemas_dir = Path(resolve_api_runtime_root()) / "Schemas"
  sizes = []
  for schema_path in schemas_dir.glob("*.json"):
    toolset = schema_path.stem
    for spec in json.loads(schema_path.read_text(encoding="utf-8")):
      record = {
          "toolset": toolset,
          "tool": {
              "name": spec["name"],
              "full_name": f"{toolset}_{spec['name']}",
              "description": spec.get("description", ""),
              "endpoint": f"POST /{toolset}/{spec['name']}",
              "parameters": spec.get("parameters", {}),
          },
      }
      sizes.append((
          openclaw_string_units(
              json.dumps(record, ensure_ascii=False, separators=(",", ":"))
          ),
          toolset,
          spec["name"],
      ))

  assert sizes
  largest_size, largest_toolset, largest_tool = max(sizes)
  assert largest_size < _OPENCLAW_TOOL_RESULT_MAX_CHARS, (
      largest_toolset,
      largest_tool,
      largest_size,
  )


def test_approved_whole_toolset_discovery_records_fit_openclaw_cap():
  from fastapi import FastAPI
  from fastapi.testclient import TestClient
  from multiverse_cli.release import APPROVED_TOOL_VERSION

  from multiverse.harnesses.openclaw.backend import _OPENCLAW_TOOL_RESULT_MAX_CHARS
  from multiverse.harnesses.openclaw.policy import openclaw_string_units
  from multiverse.tool_server.surface import register_discovery_endpoints

  schemas_dir = Path(resolve_api_runtime_root()) / "Schemas"
  all_tools = {}
  for schema_path in schemas_dir.glob("*.json"):
    all_tools[schema_path.stem] = {
        spec["name"]: {
            "func": lambda **_: None,
            "spec": {
                "description": spec.get("description", ""),
                "parameters": spec.get("parameters", {}),
            },
        }
        for spec in json.loads(schema_path.read_text(encoding="utf-8"))
    }

  assert all_tools
  app = FastAPI()
  register_discovery_endpoints(app, all_tools)
  client = TestClient(app)
  root_response = client.get("/discover")
  assert root_response.status_code == 200
  assert (
      openclaw_string_units(root_response.text)
      < _OPENCLAW_TOOL_RESULT_MAX_CHARS
  )

  sizes = []
  for toolset in all_tools:
    response = client.get(f"/discover/{toolset}")
    assert response.status_code == 200
    sizes.append((openclaw_string_units(response.text), toolset))

  largest_size, largest_toolset = max(sizes)
  assert largest_size < _OPENCLAW_TOOL_RESULT_MAX_CHARS, (
      largest_toolset,
      largest_size,
  )


# --- Error surfacing: a tool exception becomes an observation, not a 500 ------


def _raising_tool(exc):
  """A fake tool whose body raises `exc` when called."""

  def f(**kwargs):
    raise exc

  f.spec = {"description": "boom", "parameters": {}}
  return f


def test_tool_error_text_matches_in_process_format():
  """tool_error_text must reproduce execute_func's exact string, so the harness
  agent and the bare harness agent see byte-identical error observations."""
  from multiverse.tool_server.serving import tool_error_text

  assert (
      tool_error_text(KeyError("x"))
      == "An error occurred while executing the function:"
      " {'KeyError': \"'x'\"}."
  )
  assert (
      tool_error_text(ValueError("bad input"))
      == "An error occurred while executing the function:"
      " {'ValueError': 'bad input'}."
  )


def test_rest_handler_returns_error_string_not_500():
  """A tool that raises must yield HTTP 200 with the in-process error string as
  the result — NOT an HTTP 500 (which the framework would treat as a transport
  failure rather than a tool observation)."""
  from fastapi import FastAPI
  from fastapi.testclient import TestClient

  from multiverse.tool_server.harness_server import register_tool_endpoints
  from multiverse.tool_server.serving import tool_error_text

  func = _raising_tool(ValueError("nope"))
  app = FastAPI()
  register_tool_endpoints(app, "svc", {"do": {"func": func, "spec": func.spec}})
  client = TestClient(app)

  resp = client.post("/svc/do", json={})
  assert resp.status_code == 200, resp.text
  body = resp.json()
  assert body["result"] == tool_error_text(ValueError("nope"))


def test_mcp_handler_returns_error_string_not_error_object():
  """The MCP path must deliver the same in-process error string as a normal
  tool result (serialized like a successful string result), not a bespoke
  {"error": ...} object."""
  import json as _json

  from multiverse.tool_server.serving import tool_error_text

  func = _raising_tool(ValueError("nope"))
  all_tools = {"svc": {"do": {"func": func, "spec": func.spec}}}
  result = _drive_mcp_call(all_tools, "svc_do", {})

  # call_tool returns a ServerResult wrapping a CallToolResult.
  call_result = getattr(result, "root", result)
  text = call_result.content[0].text
  assert text == _json.dumps(tool_error_text(ValueError("nope")), default=str)
  # It's a plain JSON string (the error text), not a bespoke {"error": ...} dict.
  assert isinstance(_json.loads(text), str)


# --- /_db_state must match the in-process dblevel representation (minified) ---


def _inject_db_module(svc, db, minifier=None):
  """Register a fake <svc>.SimulationEngine.db in sys.modules."""
  pkg = types.ModuleType(svc)
  sim = types.ModuleType(f"{svc}.SimulationEngine")
  dbmod = types.ModuleType(f"{svc}.SimulationEngine.db")
  dbmod.DB = db
  if minifier is not None:
    dbmod.get_minified_state = minifier
  for name, mod in [
      (svc, pkg),
      (f"{svc}.SimulationEngine", sim),
      (f"{svc}.SimulationEngine.db", dbmod),
  ]:
    sys.modules[name] = mod
  return [svc, f"{svc}.SimulationEngine", f"{svc}.SimulationEngine.db"]


def _get_db_state(svc, db, minifier=None):
  from fastapi import FastAPI
  from fastapi.testclient import TestClient

  from multiverse.tool_server.control import register_db_state_endpoints

  names = _inject_db_module(svc, db, minifier)
  try:
    app = FastAPI()
    register_db_state_endpoints(app, [svc])
    return TestClient(app).get(f"/{svc}/_db_state")
  finally:
    for n in names:
      sys.modules.pop(n, None)


def test_db_state_endpoint_returns_minified_state():
  """The harness /_db_state must return get_minified_state() (matching the
  in-process dblevel path) so its db_diff denoises the same volatile fields
  (timestamps/last_modified). Returning the raw DB would add timestamp noise
  the LLM-agent diff drops — a dblevel scoring asymmetry on
  salespower/gridwell_mail.
  """
  full = {"records": {"r1": {"x": 1}}, "timestamps": {"r1": 123}}
  resp = _get_db_state(
      "fakesvc", full, minifier=lambda: {"records": {"r1": {"x": 1}}}
  )
  assert resp.status_code == 200, resp.text
  assert resp.json() == {"records": {"r1": {"x": 1}}}  # minified, no timestamps


def test_db_state_endpoint_falls_back_to_raw_db_without_minifier():
  """A module with no get_minified_state still serves its raw DB."""
  resp = _get_db_state("fakesvc2", {"a": 1})
  assert resp.status_code == 200, resp.text
  assert resp.json() == {"a": 1}


def test_db_state_endpoint_fails_when_the_minifier_raises():
  """A failed minification must not return the raw database.
  Initial and final snapshots must use the same representation so timestamp
  formatting changes do not create false database differences. Failed
  capture leaves the sample unscored and eligible for retry."""

  def boom():
    raise ValueError("validation failed")

  resp = _get_db_state("fakesvc3", {"a": 1}, minifier=boom)
  assert resp.status_code == 503, resp.text
  assert "transient_infra" in resp.text
  assert "fakesvc3" in resp.text


def test_db_state_failure_names_the_endpoint_service():
  """Each dynamically registered handler must retain its own service name."""
  from fastapi import FastAPI
  from fastapi.testclient import TestClient

  from multiverse.tool_server.control import register_db_state_endpoints

  def fail_alpha():
    raise ValueError("alpha failed")

  def fail_beta():
    raise ValueError("beta failed")

  names = []
  names.extend(_inject_db_module("alpha_service", {}, fail_alpha))
  names.extend(_inject_db_module("beta_service", {}, fail_beta))
  try:
    app = FastAPI()
    register_db_state_endpoints(app, ["alpha_service", "beta_service"])
    client = TestClient(app)
    alpha = client.get("/alpha_service/_db_state")
    beta = client.get("/beta_service/_db_state")
    assert alpha.status_code == 503
    assert beta.status_code == 503
    assert "alpha_service" in alpha.text
    assert "beta_service" not in alpha.text
    assert "beta_service" in beta.text
    assert "alpha_service" not in beta.text
  finally:
    for name in names:
      sys.modules.pop(name, None)


def test_db_state_endpoint_still_serves_the_minified_state(self=None):
  """The happy path is unchanged."""
  resp = _get_db_state("fakesvc4", {"a": 1}, minifier=lambda: {"a": "min"})
  assert resp.status_code == 200, resp.text
  assert resp.json() == {"a": "min"}


# --- MCP schema dialects: default (null-union) vs gemini-safe ---------------
# Gemini's function-declaration proto rejects `type: ["null", X]` unions
# with function-declaration validation errors. Gemini action models use
# the nullable shape with `"default": null` removed.

_NULLABLE_SPEC = {
    "type": "object",
    "properties": {
        "end_date": {
            "type": "string",
            "nullable": True,
            "default": None,
            "description": "optional end",
        },
        "mods": {
            "type": "array",
            "nullable": True,
            "default": None,
            "items": {"type": "string"},
        },
        "count": {"type": "integer"},
    },
}


def test_mcp_default_dialect_serves_null_unions():
  from multiverse.tool_server.surface import mcp_input_schema

  out = mcp_input_schema(_NULLABLE_SPEC, gemini_safe=False)
  assert out["properties"]["end_date"]["type"] == ["null", "string"]
  assert out["properties"]["mods"]["type"] == ["null", "array"]
  assert "nullable" not in out["properties"]["end_date"]
  assert "default" not in out["properties"]["end_date"]
  # untouched non-nullable field
  assert out["properties"]["count"] == {"type": "integer"}


def test_mcp_default_dialect_nullable_constraints_also_admit_null():
  import jsonschema

  from multiverse.tool_server.surface import mcp_input_schema

  out = mcp_input_schema(
      {
          "type": "object",
          "properties": {
              "choice": {
                  "type": "string",
                  "nullable": True,
                  "enum": ["alpha", "beta"],
              },
              "scalar": {
                  "nullable": True,
                  "anyOf": [{"type": "string"}, {"type": "integer"}],
              },
          },
      },
      gemini_safe=False,
  )

  choice = out["properties"]["choice"]
  assert choice["type"] == ["null", "string"]
  assert choice["enum"] == [None, "alpha", "beta"]
  assert out["properties"]["scalar"]["anyOf"][-1] == {"type": "null"}

  # Constraints that do not become nullable merely by widening ``type`` use
  # an outer union. Even a oneOf branch which already accepts null cannot make
  # the outer anyOf ambiguous.
  for constrained in (
      {"type": "string", "nullable": True, "const": "fixed"},
      {
          "nullable": True,
          "oneOf": [{"type": "string"}, {}],
      },
      {
          "type": "string",
          "nullable": True,
          "allOf": [{"pattern": "^fixed$"}],
      },
  ):
    jsonschema.validate(
        instance=None,
        schema=mcp_input_schema(constrained, gemini_safe=False),
    )


def test_mcp_gemini_dialect_keeps_nullable_and_single_type():
  from multiverse.tool_server.surface import mcp_input_schema

  out = mcp_input_schema(_NULLABLE_SPEC, gemini_safe=True)
  end = out["properties"]["end_date"]
  assert end["type"] == "string"  # NO union — gemini proto rejects it
  assert end["nullable"] is True  # gemini understands OpenAPI nullable
  assert "default" not in end  # AJV useDefaults poison still removed
  mods = out["properties"]["mods"]
  assert mods["type"] == "array" and mods["items"] == {"type": "string"}


def test_mcp_gemini_dialect_omits_enum_with_empty_string():
  import jsonschema

  from multiverse.tool_server.surface import jsonschema_execution_schema
  from multiverse.tool_server.surface import mcp_input_schema

  schema = {
      "type": "object",
      "properties": {
          "CallType": {
              "type": "string",
              "nullable": True,
              "enum": ["Inbound", "Outbound", ""],
              "description": "Empty string clears the field.",
          },
          "Status": {
              "type": "string",
              "enum": ["Open", "Closed"],
          },
      },
  }

  advertised = mcp_input_schema(schema, gemini_safe=True)
  call_type = advertised["properties"]["CallType"]
  assert "enum" not in call_type
  assert call_type["description"] == "Empty string clears the field."
  assert advertised["properties"]["Status"]["enum"] == ["Open", "Closed"]

  # Execution validation remains exact because it uses the canonical schema.
  execution = jsonschema_execution_schema(schema)
  for value in ("Inbound", "Outbound", "", None):
    jsonschema.validate({"CallType": value}, execution)
  with pytest.raises(jsonschema.ValidationError):
    jsonschema.validate({"CallType": "Sideways"}, execution)

  # Non-Gemini MCP clients keep the source enum (plus explicit nullability).
  default = mcp_input_schema(schema, gemini_safe=False)
  assert default["properties"]["CallType"]["enum"] == [
      None,
      "Inbound",
      "Outbound",
      "",
  ]


def test_schema_rewrites_do_not_treat_property_names_or_defaults_as_keywords():
  from multiverse.tool_server.surface import jsonschema_execution_schema
  from multiverse.tool_server.surface import mcp_input_schema

  schema = {
      "type": "object",
      "properties": {
          "type": {"type": "string", "nullable": True},
          "nullable": {"type": "integer", "nullable": True},
          "anyOf": {"type": "boolean", "nullable": True},
          "payload": {
              "type": "object",
              "default": {"type": "literal", "nullable": True},
          },
      },
  }

  mcp = mcp_input_schema(schema, gemini_safe=False)
  assert set(mcp["properties"]) == {"type", "nullable", "anyOf", "payload"}
  assert mcp["properties"]["type"]["type"] == ["null", "string"]
  assert mcp["properties"]["nullable"]["type"] == ["null", "integer"]
  assert mcp["properties"]["anyOf"]["type"] == ["null", "boolean"]
  assert mcp["properties"]["payload"]["default"] == {
      "type": "literal",
      "nullable": True,
  }

  execution = jsonschema_execution_schema(schema)
  assert set(execution["properties"]) == set(mcp["properties"])
  assert execution["properties"]["nullable"]["anyOf"][1] == {"type": "null"}


def test_mcp_gemini_dialect_env_gate(monkeypatch):
  """serve_harness picks the dialect from MULTIVERSE_ACTION_MODEL (set by runner)."""
  from fastapi import FastAPI
  from fastapi.testclient import TestClient

  from multiverse.tool_server import harness_server as sh

  monkeypatch.setattr(sh, "_GEMINI_SAFE_SCHEMAS", True)
  app = FastAPI()
  sh.register_schema_endpoints(
      app,
      {
          "demo": {
              "search": {
                  "func": lambda: None,
                  "spec": {"parameters": _NULLABLE_SPEC},
              }
          }
      },
  )
  out = (
      TestClient(app)
      .get("/_control/tools/mcp")
      .json()["tools"][0]["inputSchema"]
  )
  assert out["properties"]["end_date"]["type"] == "string"


def test_mcp_gemini_dialect_accepts_explicit_optional_null(monkeypatch):
  """The MCP SDK's jsonschema validator does not understand OpenAPI's
  ``nullable`` keyword.  Gemini-safe schemas therefore rely on MultiVerse's
  existing Pydantic input model, which must accept an explicit optional null
  and invoke the connector with that value intact.
  """
  from multiverse.tool_server import harness_server as serve_harness

  spec = {
      "description": "Create a contact.",
      "parameters": {
          "type": "object",
          "properties": {
              "contact_photo_url": {
                  "type": "string",
                  "nullable": True,
              }
          },
      },
  }
  func, received = _capturing_tool(spec)
  monkeypatch.setattr(serve_harness, "_GEMINI_SAFE_SCHEMAS", True)

  response = _drive_mcp_call(
      {"contacts": {"create": {"func": func, "spec": spec}}},
      "contacts_create",
      {"contact_photo_url": None},
  )

  assert response.root.isError is False
  assert received == {"contact_photo_url": None}


def test_mcp_gemini_dialect_still_rejects_wrong_non_null_type(monkeypatch):
  """Disabling only the incompatible SDK validator must not make Gemini
  calls unvalidated: MultiVerse's authoritative Pydantic adapter still rejects
  invalid non-null values before the connector executes.
  """
  from multiverse.tool_server import harness_server as serve_harness

  spec = {
      "description": "Create a contact.",
      "parameters": {
          "type": "object",
          "properties": {
              "contact_photo_url": {
                  "type": "string",
                  "nullable": True,
              }
          },
      },
  }
  func, received = _capturing_tool(spec)
  monkeypatch.setattr(serve_harness, "_GEMINI_SAFE_SCHEMAS", True)

  response = _drive_mcp_call(
      {"contacts": {"create": {"func": func, "spec": spec}}},
      "contacts_create",
      {"contact_photo_url": 123},
  )

  assert response.root.isError is True
  assert received == {}
  assert "Input validation error" in response.root.content[0].text


@pytest.mark.parametrize(
    ("parameters", "arguments"),
    [
        (
            {
                "type": "object",
                "properties": {
                    "choice": {"type": "string", "enum": ["allowed"]}
                },
            },
            {"choice": "forbidden"},
        ),
        (
            {
                "type": "object",
                "properties": {"count": {"type": "integer", "minimum": 2}},
            },
            {"count": 1},
        ),
        (
            {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "pattern": "^[A-Z]+$"}
                },
            },
            {"code": "lowercase"},
        ),
        (
            {
                "type": "object",
                "properties": {"known": {"type": "string"}},
                "additionalProperties": False,
            },
            {"known": "yes", "unexpected": "must not be dropped"},
        ),
    ],
)
def test_mcp_gemini_dialect_enforces_complete_schema_constraints(
    monkeypatch, parameters, arguments
):
  """The nullable workaround must not weaken unrelated schema rules."""
  from multiverse.tool_server import harness_server as serve_harness

  spec = {"description": "Constrained tool.", "parameters": parameters}
  func, received = _capturing_tool(spec)
  monkeypatch.setattr(serve_harness, "_GEMINI_SAFE_SCHEMAS", True)

  response = _drive_mcp_call(
      {"demo": {"constrained": {"func": func, "spec": spec}}},
      "demo_constrained",
      arguments,
  )

  assert response.root.isError is True
  assert received == {}
  assert "Input validation error" in response.root.content[0].text


def test_mcp_gemini_dialect_accepts_required_nullable_nested_value(
    monkeypatch,
):
  """Required means the key must exist; nullable means its value may be null."""
  from multiverse.tool_server import harness_server as serve_harness

  spec = {
      "description": "Update nested settings.",
      "parameters": {
          "type": "object",
          "properties": {
              "settings": {
                  "type": "object",
                  "properties": {
                      "label": {
                          "type": "string",
                          "nullable": True,
                          "enum": ["primary", "secondary"],
                      }
                  },
                  "required": ["label"],
              }
          },
          "required": ["settings"],
      },
  }
  func, received = _capturing_tool(spec)
  monkeypatch.setattr(serve_harness, "_GEMINI_SAFE_SCHEMAS", True)

  response = _drive_mcp_call(
      {"demo": {"nested": {"func": func, "spec": spec}}},
      "demo_nested",
      {"settings": {"label": None}},
  )

  assert response.root.isError is False
  assert received == {"settings": {"label": None}}


def test_mcp_gemini_dialect_accepts_nullable_anyof_null(monkeypatch):
  """Nullable union nodes have no top-level type to turn into a type list."""
  from multiverse.tool_server import harness_server as serve_harness

  spec = {
      "description": "Set a scalar.",
      "parameters": {
          "type": "object",
          "properties": {
              "value": {
                  "nullable": True,
                  "anyOf": [{"type": "string"}, {"type": "integer"}],
              }
          },
          "required": ["value"],
      },
  }
  func, received = _capturing_tool(spec)
  monkeypatch.setattr(serve_harness, "_GEMINI_SAFE_SCHEMAS", True)

  response = _drive_mcp_call(
      {"demo": {"union": {"func": func, "spec": spec}}},
      "demo_union",
      {"value": None},
  )

  assert response.root.isError is False
  assert received == {"value": None}


@pytest.mark.parametrize(
    ("items_schema", "items"),
    [
        (
            {"type": "string", "nullable": True},
            [None, "present"],
        ),
        (
            {
                "type": "object",
                "nullable": True,
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            },
            [None, {"name": "present"}],
        ),
    ],
)
def test_mcp_gemini_dialect_accepts_nullable_array_items(
    monkeypatch, items_schema, items
):
  """The normalizing Pydantic adapter must preserve nested nullability."""
  from multiverse.tool_server import harness_server as serve_harness

  spec = {
      "description": "Set a list.",
      "parameters": {
          "type": "object",
          "properties": {"items": {"type": "array", "items": items_schema}},
          "required": ["items"],
      },
  }
  func, received = _capturing_tool(spec)
  monkeypatch.setattr(serve_harness, "_GEMINI_SAFE_SCHEMAS", True)

  response = _drive_mcp_call(
      {"demo": {"array": {"func": func, "spec": spec}}},
      "demo_array",
      {"items": items},
  )

  assert response.root.isError is False
  assert received == {"items": items}


def test_mcp_default_dialect_keeps_sdk_input_validation(monkeypatch):
  """The provider exception is Gemini-only; the ordinary null-union MCP
  dialect must retain the SDK's input validator.
  """
  from multiverse.tool_server import harness_server as serve_harness

  spec = {
      "description": "Count contacts.",
      "parameters": {
          "type": "object",
          "properties": {"count": {"type": "integer"}},
      },
  }
  func, received = _capturing_tool(spec)
  monkeypatch.setattr(serve_harness, "_GEMINI_SAFE_SCHEMAS", False)

  response = _drive_mcp_call(
      {"contacts": {"count": {"func": func, "spec": spec}}},
      "contacts_count",
      {"count": "not-an-integer"},
  )

  assert response.root.isError is True
  assert received == {}
  assert "Input validation error" in response.root.content[0].text


def test_mcp_default_dialect_accepts_nullable_enum_null(monkeypatch):
  """Non-Gemini MCP validation must share the nullable semantics."""
  from multiverse.tool_server import harness_server as serve_harness

  spec = {
      "description": "Set a choice.",
      "parameters": {
          "type": "object",
          "properties": {
              "choice": {
                  "type": "string",
                  "nullable": True,
                  "enum": ["alpha", "beta"],
              }
          },
          "required": ["choice"],
      },
  }
  func, received = _capturing_tool(spec)
  monkeypatch.setattr(serve_harness, "_GEMINI_SAFE_SCHEMAS", False)

  response = _drive_mcp_call(
      {"demo": {"enum": {"func": func, "spec": spec}}},
      "demo_enum",
      {"choice": None},
  )

  assert response.root.isError is False
  assert received == {"choice": None}


# --- Assertion failures: model verdict vs infrastructure ------------------


def _assertion_test_client():
  from fastapi import FastAPI
  from fastapi.testclient import TestClient

  from multiverse.tool_server.control import register_evaluator_control_endpoints

  app = FastAPI()
  register_evaluator_control_endpoints(app)
  return TestClient(app)


def _run_assertions(code):
  return _assertion_test_client().post(
      "/_control/run_assertions", json={"code_blocks": [code]}
  )


def test_assertion_error_is_a_scored_model_failure():
  resp = _run_assertions("assert 1 == 2, 'issue count wrong'")
  assert resp.status_code == 200, resp.text
  body = resp.json()
  assert body["success"] is False
  assert body["error_kind"] == "assertion"


def test_unexpected_key_error_is_a_scored_model_failure():
  resp = _run_assertions("d = {}\nd['issue-the-model-should-have-made']")
  body = resp.json()
  assert body["success"] is False
  assert body["error_kind"] == "assertion"
  assert body["message"].startswith("KeyError:")
  assert body["message"].endswith("(line 2)")
  assert body["failing_line"] == 2


def test_provider_looking_generic_prose_is_not_trusted_as_infra():
  """Free-form prose cannot manufacture a typed infrastructure verdict."""
  for message in (
      "503 service unavailable",
      "too many requests",
      "transient_infra",
  ):
    body = _run_assertions(f"raise RuntimeError({message!r})").json()
    assert body["success"] is False, body
    assert body["error_kind"] == "assertion", body
    assert body["message"].startswith("RuntimeError:"), body


def test_requests_read_timeout_is_not_a_verdict():
  """`requests.exceptions.ReadTimeout` is infrastructure, not a verdict.

  The exception type is the evidence, not its wording. A phrase list that
  matches socket.timeout('The read operation timed out') does not cover the
  message that `requests` produces for a connection-pool read timeout, so
  this test raises that exact exception.
  """
  code = (
      "import requests.exceptions as rx\n"
      "raise rx.ReadTimeout(\"HTTPConnectionPool(host='localhost',"
      ' port=7143): Read timed out. (read timeout=120)")'
  )
  body = _run_assertions(code).json()
  assert body["success"] is None, body
  assert body["error_kind"] == "infra"
  assert body["failure_disposition"] == {
      "disposition": "transient_infra",
      "error_kind": "assertion_transport",
      "phase": "assertion",
  }


def test_provider_infra_inside_assertion_code_is_not_a_verdict():
  """A backend timeout/429 inside assertion code says nothing about the model.

  It must not become `success: False`, a scored failure manufactured from
  an infrastructure fault.
  """
  code = "import socket\nraise socket.timeout('The read operation timed out')"
  resp = _run_assertions(code)
  body = resp.json()
  assert body["success"] is None
  assert body["error_kind"] == "infra"
  assert body["failure_disposition"] == {
      "disposition": "transient_infra",
      "error_kind": "assertion_transport",
      "phase": "assertion",
  }


def test_structured_invalid_key_inside_assertion_is_setup_infra():
  code = (
      "from google.genai import errors\n"
      "raise errors.ClientError(400, {'error': {'code': 400,"
      " 'status': 'API_KEY_INVALID', 'message': 'rejected'}})"
  )

  body = _run_assertions(code).json()

  assert body["success"] is None
  assert body["error_kind"] == "infra"
  assert body["failure_disposition"] == {
      "disposition": "setup_infra",
      "error_kind": "authentication",
      "provider": "google",
      "http_status": 400,
      "phase": "assertion",
      "provider_reason": "api_key_invalid",
  }


def test_unclassified_provider_error_inside_assertion_is_unresolved():
  code = (
      "ProviderError = type('ProviderError', (Exception,),"
      " {'__module__': 'anthropic'})\n"
      "error = ProviderError('workspace API usage limits')\n"
      "error.status_code = 400\n"
      "raise error"
  )

  body = _run_assertions(code).json()

  assert body["success"] is None
  assert body["error_kind"] == "unresolved"
  assert body["unresolved_failure"] == {
      "error_kind": "assertion_provider_unclassified",
      "provider": "anthropic",
      "http_status": 400,
      "phase": "assertion",
      "detail": (
          "final assertion cell 1 raised an unclassified provider exception"
      ),
  }


def test_raw_http_auth_status_inside_assertion_is_unresolved_without_provider():
  code = (
      "HTTPStatusError = type('HTTPStatusError', (Exception,),"
      " {'__module__': 'httpx'})\n"
      "error = HTTPStatusError('local control endpoint rejected request')\n"
      "error.status_code = 403\n"
      "raise error"
  )

  body = _run_assertions(code).json()

  assert body["success"] is None
  assert body["error_kind"] == "unresolved"
  assert body["unresolved_failure"] == {
      "error_kind": "assertion_http_status_unclassified",
      "phase": "assertion",
      "detail": (
          "final assertion cell 1 raised an ambiguous HTTP authentication"
          " status"
      ),
  }


def test_passing_assertions_unchanged():
  resp = _run_assertions("assert True")
  body = resp.json()
  assert body["success"] is True
  assert body["error_kind"] == "assertion"


def test_main_guarded_assertion_is_actually_executed():
  """Notebook-style ``__main__`` guards must not turn a verifier into a no-op."""
  code = (
      "def verify():\n"
      "  assert False, 'guarded verifier ran'\n"
      "\n"
      "if __name__ == '__main__':\n"
      "  verify()\n"
  )
  body = _run_assertions(code).json()
  assert body["success"] is False
  assert body["error_kind"] == "assertion"
  assert body["message"] == "guarded verifier ran"


def test_system_exit_is_scored_and_not_allowed_to_escape():
  body = _run_assertions("raise SystemExit('verifier requested exit')").json()
  assert body["success"] is False
  assert body["error_kind"] == "assertion"
  assert body["message"] == "SystemExit: verifier requested exit (line 1)"
  assert body["failing_line"] == 1


def test_assertion_execution_id_returns_cached_verdict_without_reexecution():
  """An ambiguous client retry must observe, not repeat, verifier effects."""
  import builtins

  counter = "_multiverse_assertion_idempotency_counter"
  if hasattr(builtins, counter):
    delattr(builtins, counter)
  code = (
      "import builtins\n"
      f"builtins.{counter} = getattr(builtins, {counter!r}, 0) + 1\n"
      "assert True\n"
  )
  payload = {
      "code_blocks": [code],
      "assertion_execution_id": "a" * 32,
  }
  client = _assertion_test_client()
  try:
    first = client.post("/_control/run_assertions", json=payload)
    second = client.post("/_control/run_assertions", json=payload)
    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert first.json() == second.json()
    assert first.json()["assertion_execution_id"] == "a" * 32
    assert getattr(builtins, counter) == 1
  finally:
    if hasattr(builtins, counter):
      delattr(builtins, counter)


@pytest.mark.parametrize(
    ("suffix", "terminal_code", "expected_success", "expected_kind"),
    [
        (
            "failure",
            "assert False, 'real verifier failure'",
            False,
            "assertion",
        ),
        (
            "infra",
            "import socket\nraise socket.timeout('provider stalled')",
            None,
            "infra",
        ),
    ],
)
def test_assertion_execution_id_caches_every_completed_verdict(
    suffix, terminal_code, expected_success, expected_kind
):
  """Failures and in-band infra are completed executions, not replay cues."""
  import builtins

  counter = f"_multiverse_cached_assertion_{suffix}"
  if hasattr(builtins, counter):
    delattr(builtins, counter)
  code = (
      "import builtins\n"
      f"builtins.{counter} = getattr(builtins, {counter!r}, 0) + 1\n"
      f"{terminal_code}\n"
  )
  payload = {
      "code_blocks": [code],
      "assertion_execution_id": ("c" if suffix == "failure" else "d") * 32,
  }
  client = _assertion_test_client()
  try:
    first = client.post("/_control/run_assertions", json=payload)
    second = client.post("/_control/run_assertions", json=payload)
    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert first.json() == second.json()
    assert first.json()["success"] is expected_success
    assert first.json()["error_kind"] == expected_kind
    assert getattr(builtins, counter) == 1
  finally:
    if hasattr(builtins, counter):
      delattr(builtins, counter)


def test_assertion_execution_id_is_bound_to_exact_code():
  """One ID cannot be reused to substitute a different assertion program."""
  import builtins

  first_counter = "_multiverse_assertion_binding_first"
  second_counter = "_multiverse_assertion_binding_second"
  for name in (first_counter, second_counter):
    if hasattr(builtins, name):
      delattr(builtins, name)
  client = _assertion_test_client()
  execution_id = "b" * 32
  first_code = f"import builtins\nbuiltins.{first_counter} = 1\n"
  second_code = f"import builtins\nbuiltins.{second_counter} = 1\n"
  try:
    first = client.post(
        "/_control/run_assertions",
        json={
            "code_blocks": [first_code],
            "assertion_execution_id": execution_id,
        },
    )
    mismatch = client.post(
        "/_control/run_assertions",
        json={
            "code_blocks": [second_code],
            "assertion_execution_id": execution_id,
        },
    )
    assert first.status_code == 200, first.text
    assert mismatch.status_code == 409, mismatch.text
    assert getattr(builtins, first_counter) == 1
    assert not hasattr(builtins, second_counter)
  finally:
    for name in (first_counter, second_counter):
      if hasattr(builtins, name):
        delattr(builtins, name)


def test_assertion_request_without_execution_id_executes_every_time():
  """A request without an execution ID executes on every request."""
  import builtins

  counter = "_multiverse_one_shot_assertion_counter"
  if hasattr(builtins, counter):
    delattr(builtins, counter)
  code = (
      "import builtins\n"
      f"builtins.{counter} = getattr(builtins, {counter!r}, 0) + 1\n"
  )
  client = _assertion_test_client()
  try:
    first = client.post(
        "/_control/run_assertions", json={"code_blocks": [code]}
    )
    second = client.post(
        "/_control/run_assertions", json={"code_blocks": [code]}
    )
    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert "assertion_execution_id" not in first.json()
    assert getattr(builtins, counter) == 2
  finally:
    if hasattr(builtins, counter):
      delattr(builtins, counter)


def test_invalid_assertion_execution_id_is_rejected_before_execution():
  import builtins

  marker = "_multiverse_invalid_assertion_id_executed"
  if hasattr(builtins, marker):
    delattr(builtins, marker)
  code = f"import builtins\nbuiltins.{marker} = True\n"
  response = _assertion_test_client().post(
      "/_control/run_assertions",
      json={"code_blocks": [code], "assertion_execution_id": "not-a-uuid"},
  )
  assert response.status_code == 422, response.text
  assert not hasattr(builtins, marker)


@pytest.mark.parametrize(
    "command",
    (
        "pip install requests",
        "python -m pip install numpy",
        "uv pip install -r /tmp/other-requirements.txt",
        "uv add httpx",
    ),
)
def test_db_init_rejects_unexpected_installs_loudly(monkeypatch, command):
  """The harness environment is locked: an unexpected install must raise, not
  run (and have its failure merely logged) — same contract as the eval worker.
  """
  from multiverse.tool_server import harness_server as serve_harness

  invoked = []
  monkeypatch.setattr(
      serve_harness.subprocess,
      "run",
      lambda *args, **kwargs: invoked.append((args, kwargs)),
  )

  with pytest.raises(RuntimeError, match="locked harness environment"):
    serve_harness.run_db_init(f"!{command}\nvalue = 1", "/content/APIs")

  assert invoked == []


def test_db_init_still_runs_ordinary_shell_commands(monkeypatch):
  from multiverse.tool_server import harness_server as serve_harness

  invoked = []
  monkeypatch.setattr(
      serve_harness.subprocess,
      "run",
      lambda *args, **kwargs: invoked.append((args, kwargs)),
  )

  serve_harness.run_db_init("!echo ready\nvalue = 1", "/content/APIs")

  assert len(invoked) == 1
  assert invoked[0][0][0] == "echo ready"
