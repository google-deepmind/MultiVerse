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

"""Tests for multiverse.tool_server.playground_server."""

from fastapi.testclient import TestClient
from multiverse_cli.runtime import resolve_api_runtime_root
import pytest

from multiverse.tool_server import playground_server
from multiverse.tool_server.playground_server import API_STRUCTURE
from multiverse.tool_server.playground_server import app
from multiverse.tool_server.playground_server import generate_json_example
from multiverse.tool_server.playground_server import json_schema_to_pydantic
from multiverse.tool_server.playground_server import params_to_kwargs
from multiverse.tool_server.playground_server import register_tool_endpoint

client = TestClient(app)


def test_health_check():
  response = client.get("/health")
  assert response.status_code == 200
  assert response.json() == {"status": "ok"}


def test_playground_html():
  response = client.get("/playground")
  assert response.status_code == 200
  # The tab title starts with the name of the page, so that the tabs of the
  # MultiVerse pages can be told apart when they are narrow.
  assert "<title>API playground · MultiVerse</title>" in response.text


def test_playground_page_loads_nothing_from_other_hosts():
  """The page works in a sandbox without network access."""
  text = client.get("/playground").text
  assert "https://" not in text
  assert "http://" not in text
  for placeholder in ("__TITLE__", "__STYLE__", "__SCRIPT__"):
    assert placeholder not in text


@pytest.mark.parametrize("path", ["/docs", "/redoc"])
def test_reference_pages_have_their_own_title_and_the_playground_icon(path):
  response = client.get(path)
  assert response.status_code == 200
  assert "<title>API reference · MultiVerse</title>" in response.text
  assert "/playground/favicon.ico?v=5" in response.text
  assert "fastapi.tiangolo.com" not in response.text


def test_root_leads_to_the_playground():
  response = client.get("/", follow_redirects=False)
  assert response.status_code in (302, 307)
  assert response.headers["location"] == "/playground"


def test_playground_favicon_is_served_in_its_own_color():
  response = client.get("/playground/favicon.svg")
  assert response.status_code == 200
  assert response.headers["content-type"].startswith("image/svg+xml")
  assert response.text.lstrip().startswith("<svg")
  # The orange tile of the playground, not the tile of another page.
  assert 'fill="#c96a12"' in response.text

  png = client.get("/playground/favicon-32.png")
  assert png.status_code == 200
  assert png.headers["content-type"] == "image/png"
  assert png.content.startswith(b"\x89PNG")

  ico = client.get("/playground/favicon.ico?v=5")
  assert ico.status_code == 200
  assert ico.headers["content-type"] == "image/x-icon"

  page = client.get("/playground").text
  assert 'href="/playground/favicon.ico?v=5"' in page
  assert 'href="/playground/favicon.svg?v=5"' in page
  assert 'href="/playground/favicon-32.png?v=5"' in page
  assert 'href="/apple-touch-icon.png?v=4"' in page
  touch_icon = client.get("/apple-touch-icon.png")
  assert touch_icon.status_code == 200
  assert touch_icon.headers["content-type"] == "image/png"
  assert touch_icon.content.startswith(b"\x89PNG")


def test_only_the_favicon_files_are_served_from_the_static_folder():
  assert client.get("/playground/logo.svg").status_code == 404
  assert client.get("/playground/..%2Fserving.py").status_code == 404


def test_api_info_counts_the_registered_tools(monkeypatch):
  structure = {
      "alpha": {"tools": [{"name": "a"}, {"name": "b"}], "has_db": True},
      "beta": {"tools": [{"name": "c"}], "has_db": False},
  }
  monkeypatch.setattr(playground_server, "API_STRUCTURE", structure)
  monkeypatch.setenv("MULTIVERSE_API_VERSION", "v1.1.0")
  assert client.get("/api/info").json() == {
      "api_version": "v1.1.0",
      "toolsets": 2,
      "tools": 3,
  }


@pytest.mark.parametrize(
    "published_port, expected", [(None, "8000"), ("7090", "7090")]
)
def test_banner_names_the_published_port(
    monkeypatch, capsys, published_port, expected
):
  if published_port is None:
    monkeypatch.delenv(playground_server.PUBLIC_PORT_ENV, raising=False)
  else:
    monkeypatch.setenv(playground_server.PUBLIC_PORT_ENV, published_port)
  with TestClient(app):
    pass
  output = capsys.readouterr().out
  assert f"http://localhost:{expected}/playground" in output
  assert f"http://localhost:{expected}/docs" in output


def test_get_api_structure_empty():
  # Assuming API_STRUCTURE starts empty or we can rely on what's there
  response = client.get("/api/structure")
  assert response.status_code == 200
  assert isinstance(response.json(), dict)


def test_generate_json_example():
  schema = {
      "properties": {
          "name": {"type": "string"},
          "age": {"type": "integer"},
          "score": {"type": "number"},
          "is_active": {"type": "boolean"},
          "tags": {"type": "array"},
          "meta": {"type": "object", "properties": {"id": {"type": "integer"}}},
      }
  }
  example = generate_json_example(schema)
  expected = {
      "name": "string_value",
      "age": 0,
      "score": 0.0,
      "is_active": False,
      "tags": [],
      "meta": {"id": 0},
  }
  assert example == expected


def test_generate_json_example_empty():
  assert generate_json_example({}) == {}
  assert generate_json_example(None) == {}


def test_json_schema_to_pydantic():
  schema = {
      "required": ["username"],
      "properties": {
          "username": {"type": "string", "description": "The user name"},
          "age": {"type": "integer"},
      },
  }
  Model = json_schema_to_pydantic("TestModel", schema)

  # Valid data
  data = {"username": "alice", "age": 30}
  model_instance = Model(**data)
  assert model_instance.username == "alice"
  assert model_instance.age == 30

  # Missing required field (should raise validation error)
  with pytest.raises(ValueError):
    Model(age=30)


def test_nested_integer_coercion():
  """Numeric coercion (float->int) must apply at every schema depth.

  Gold-trajectory arguments store every number as a float, so an integer `0`
  shows up as `0.0`. Nested objects and arrays of objects must coerce as well:
  a float that reaches a strict connector model without coercion raises a
  ValidationError.
  """
  schema = {
      "properties": {
          "count": {"type": "integer"},
          "post_info": {
              "type": "object",
              "properties": {
                  "thumbnail_offset": {"type": "integer"},
                  "title": {"type": "string"},
              },
          },
          "items": {
              "type": "array",
              "items": {
                  "type": "object",
                  "properties": {"qty": {"type": "integer"}},
              },
          },
      },
  }
  Model = json_schema_to_pydantic("NestedModel", schema)
  # Gold-trajectory arguments: every number is a float.
  out = params_to_kwargs(
      Model(
          count=5.0,
          post_info={"thumbnail_offset": 0.0, "title": "x"},
          items=[{"qty": 2.0}, {"qty": 3.0}],
      )
  )
  assert type(out["count"]) is int and out["count"] == 5
  assert type(out["post_info"]["thumbnail_offset"]) is int
  assert out["post_info"]["thumbnail_offset"] == 0
  assert [type(i["qty"]) for i in out["items"]] == [int, int]


def test_unknown_fields_are_preserved_at_every_depth():
  """The coercion adapter must not silently change request semantics.

  Connector input models remain responsible for accepting or rejecting extra
  fields. In particular, dropping an unknown nested filter can turn a narrow,
  invalid request into a valid unfiltered query.
  """
  schema = {
      "type": "object",
      "properties": {
          "criteria": {
              "type": "object",
              "properties": {"Subject": {"type": "string"}},
          }
      },
  }
  Model = json_schema_to_pydantic("PreserveExtras", schema)
  out = params_to_kwargs(
      Model(
          criteria={"Subject": "Follow up", "TaskSubtype": "Call"},
          top_level_extra="still visible to the connector",
      )
  )

  assert out == {
      "criteria": {"Subject": "Follow up", "TaskSubtype": "Call"},
      "top_level_extra": "still visible to the connector",
  }

  explicitly_open = dict(schema)
  explicitly_open["additionalProperties"] = True
  OpenModel = json_schema_to_pydantic("ExplicitlyOpen", explicitly_open)
  assert params_to_kwargs(OpenModel(root_extra=1)) == {"root_extra": 1}


def test_explicit_additional_properties_false_forbids_extras_recursively():
  schema = {
      "type": "object",
      "additionalProperties": False,
      "properties": {
          "resource": {
              "type": "object",
              "additionalProperties": False,
              "properties": {"name": {"type": "string"}},
          }
      },
  }
  Model = json_schema_to_pydantic("ForbidExtras", schema)

  assert params_to_kwargs(Model(resource={"name": "report"})) == {
      "resource": {"name": "report"}
  }
  with pytest.raises(ValueError, match="extra_forbidden"):
    Model(resource={"name": "report", "nested_extra": 1})
  with pytest.raises(ValueError, match="extra_forbidden"):
    Model(resource={"name": "report"}, root_extra=1)


def test_schema_valued_additional_properties_coerce_dynamic_values():
  schema = {
      "type": "object",
      "additionalProperties": {"type": "integer"},
  }
  Model = json_schema_to_pydantic("IntegerMap", schema)

  out = params_to_kwargs(Model(alpha=1.0, beta=2))
  assert out == {"alpha": 1, "beta": 2}
  assert all(type(value) is int for value in out.values())
  with pytest.raises(ValueError, match="int_parsing"):
    Model(alpha="not-an-integer")


def test_nested_schema_valued_additional_properties_are_preserved_and_typed():
  schema = {
      "type": "object",
      "properties": {
          "metadata": {
              "type": "object",
              "additionalProperties": {"type": "string"},
          }
      },
  }
  Model = json_schema_to_pydantic("StringMetadata", schema)

  assert params_to_kwargs(Model(metadata={"owner": "Ada"})) == {
      "metadata": {"owner": "Ada"}
  }
  with pytest.raises(ValueError, match="string_type"):
    Model(metadata={"owner": 7})


def test_register_tool_endpoint_and_invoke():
  # 1. Define a dummy tool function
  def add_numbers(a: int, b: int):
    """Adds two numbers."""
    return a + b

  # 2. Attach spec (simulating @tool_spec decorator or similar)
  add_numbers.spec = {
      "name": "add_numbers",
      "description": "Adds two numbers.",
      "parameters": {
          "type": "object",
          "required": ["a", "b"],
          "properties": {
              "a": {"type": "integer", "description": "First number"},
              "b": {"type": "integer", "description": "Second number"},
          },
      },
  }

  # 3. Register the tool
  toolset = "math_test"
  API_STRUCTURE[toolset] = {"tools": [], "has_db": False}
  register_tool_endpoint(toolset, "add_numbers", add_numbers)

  # 4. Verify API_STRUCTURE update
  assert toolset in API_STRUCTURE
  assert API_STRUCTURE[toolset]["tools"][0]["name"] == "add_numbers"
  # The page documents the parameters from the schema the tool was given.
  assert (
      API_STRUCTURE[toolset]["tools"][0]["parameters"]
      == add_numbers.spec["parameters"]
  )

  # 5. Test the endpoint via TestClient
  response = client.post(f"/{toolset}/add_numbers", json={"a": 10, "b": 20})
  assert response.status_code == 200
  assert response.json() == {"status": "success", "result": 30}

  # 6. Test invalid input (missing parameter)
  response = client.post(f"/{toolset}/add_numbers", json={"a": 10})
  # Pydantic validation error is usually 422
  assert response.status_code == 422


def test_underscore_param_preserved_via_by_alias():
  """workday tools take a real `_include` param. Pydantic can't name a field
  `_include`, so json_schema_to_pydantic renames it to `include` with
  alias `_include`. model_dump(by_alias=True) must dump it back as `_include`
  so the underlying function is invoked with the original schema name.
  Without by_alias the function would be called `get_thing(include=...)` and
  the real `_include` argument would be dropped."""
  received = {}

  def get_thing(**kwargs):
    received.update(kwargs)
    return {"received": dict(kwargs)}

  get_thing.spec = {
      "name": "get_thing",
      "description": "fake",
      "parameters": {
          "type": "object",
          "properties": {"_include": {"type": "string"}},
      },
  }
  toolset = "workday_test"
  API_STRUCTURE[toolset] = {"tools": [], "has_db": False}
  register_tool_endpoint(toolset, "get_thing", get_thing)

  response = client.post(f"/{toolset}/get_thing", json={"_include": "contacts"})
  assert response.status_code == 200, response.text
  assert received == {
      "_include": "contacts"
  }, f"expected underscore param preserved, function received {received}"


def test_register_tool_endpoint_uses_passed_spec_not_func_spec():
  """serve_apis passes the discovered FD (the committed JSON — e.g. the minified
  Google schemas) to register_tool_endpoint, which must serve THAT, not the
  function's own fuller @tool_spec."""

  def create(**kwargs):
    return {"ok": True}

  # The code's @tool_spec is fuller (extra `deep` field, verbose description).
  create.spec = {
      "name": "create",
      "description": "verbose code description",
      "parameters": {
          "type": "object",
          "properties": {"a": {"type": "string"}, "deep": {"type": "object"}},
      },
  }
  # The discovered FD (from the committed JSON) is minified.
  json_spec = {
      "name": "create_thing",
      "description": "minified",
      "parameters": {
          "type": "object",
          "properties": {"a": {"type": "string"}},
      },
  }
  toolset = "minify_test"
  API_STRUCTURE[toolset] = {"tools": [], "has_db": False}
  register_tool_endpoint(toolset, "create_thing", create, json_spec)

  entry = API_STRUCTURE[toolset]["tools"][0]
  assert entry["name"] == "create_thing"
  assert (
      entry["description"] == "minified"
  ), "playground must serve the passed JSON spec, not func.spec"


def test_anyof_array_items_accept_objects():
  """An array with anyOf object items must accept object arguments.
  A union node has no type key; defaulting it to string would reject valid
  object arguments before dispatch."""
  schema = {
      "required": ["documentId", "requests"],
      "properties": {
          "documentId": {"type": "string"},
          "requests": {
              "type": "array",
              "items": {
                  "anyOf": [
                      {
                          "type": "object",
                          "properties": {"insertText": {"type": "object"}},
                      },
                      {
                          "type": "object",
                          "properties": {"deleteContent": {"type": "object"}},
                      },
                  ]
              },
          },
      },
  }
  Model = json_schema_to_pydantic("BatchUpdate", schema)
  # Object arguments must survive conversion of the anyOf item schema.
  m = Model(
      documentId="doc1",
      requests=[{"insertText": {"text": "hi", "location": {"index": 1}}}],
  )
  assert isinstance(m.requests[0], dict)
  assert m.requests[0]["insertText"]["text"] == "hi"


def test_anyof_scalar_property_accepts_either_branch():
  schema = {
      "properties": {
          "value": {"anyOf": [{"type": "string"}, {"type": "integer"}]},
      }
  }
  Model = json_schema_to_pydantic("AnyOfScalar", schema)
  assert Model(value="text").value == "text"
  assert Model(value=7).value == 7


def test_type_array_and_ref_nodes_are_permissive():
  """`{"type": ["null","object"]}` and `$ref` nodes must not collapse to str."""
  schema = {
      "properties": {
          "nullable_obj": {"type": ["null", "object"]},
          "ref_node": {"$ref": "#/components/schemas/Thing"},
      }
  }
  Model = json_schema_to_pydantic("UnionShapes", schema)
  m = Model(nullable_obj={"a": 1}, ref_node={"b": 2})
  assert m.nullable_obj == {"a": 1}
  assert m.ref_node == {"b": 2}
  assert Model(nullable_obj=None).nullable_obj is None


def test_plain_typed_schemas_keep_strict_validation():
  """The permissive union path must not loosen ordinary typed fields."""
  schema = {
      "required": ["name"],
      "properties": {
          "name": {"type": "string"},
          "tags": {"type": "array", "items": {"type": "string"}},
      },
  }
  Model = json_schema_to_pydantic("Strict", schema)
  assert Model(name="a", tags=["x"]).tags == ["x"]
  with pytest.raises(ValueError):
    Model(tags=["x"])  # missing required 'name'


def test_live_gridwell_docs_schema_accepts_gold_shape():
  """End-to-end against the ACTIVE committed schema, not a hand-built one."""
  import json as _json
  import os

  from multiverse_cli.release import APPROVED_TOOL_VERSION

  path = os.path.join(
      resolve_api_runtime_root(),
      "Schemas",
      "gridwell_docs.json",
  )
  if not os.path.exists(path):
    pytest.fail("approved gridwell_docs schema not present")
  entries = _json.load(open(path))
  target = next(
      (
          e
          for e in entries
          if "requests" in ((e.get("parameters") or {}).get("properties") or {})
      ),
      None,
  )
  assert target is not None, "expected a tool with a 'requests' array param"
  Model = json_schema_to_pydantic("LiveBatchUpdate", target["parameters"])
  m = Model(
      documentId="doc1",
      requests=[{"insertText": {"text": "hi", "location": {"index": 1}}}],
  )
  assert isinstance(m.requests[0], dict)


def test_live_salespower_query_tasks_keeps_unknown_nested_criteria():
  """An unknown nested criteria field reaches the connector's validation.

  ``TaskSubtype`` is not a valid TaskCriteria field. The serving adapter must
  nevertheless pass it through so Salespower's strict canonical input model
  emits the intended ValidationError; deleting it here would query all tasks.
  """
  import json as _json
  import os

  from multiverse_cli.release import APPROVED_TOOL_VERSION

  path = os.path.join(
      resolve_api_runtime_root(),
      "Schemas",
      "salespower.json",
  )
  if not os.path.exists(path):
    pytest.fail("approved salespower schema not present")
  entries = _json.load(open(path))
  target = next(e for e in entries if e.get("name") == "query_tasks")
  Model = json_schema_to_pydantic(
      "LiveSalespowerQueryTasks", target["parameters"]
  )

  out = params_to_kwargs(Model(criteria={"TaskSubtype": "Call"}))

  assert out == {"criteria": {"TaskSubtype": "Call"}}
