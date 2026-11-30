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

"""Shared plumbing for the playground and benchmark harness servers.

Both servers expose API-package functions as FastAPI endpoints generated from
JSON-schema tool specs. This module keeps schema-to-Pydantic conversion and
request-body handling consistent across both servers.

Both ``docker/harness.Dockerfile`` and ``docker/playground.Dockerfile`` ship
this package next to their server entrypoints.
"""

import importlib
import json
import logging
import os
import sys
from typing import Any
from typing import Dict
from typing import List
from typing import Optional
from typing import Type

from pydantic import ConfigDict
from pydantic import create_model
from pydantic import Field

logger = logging.getLogger(__name__)

TYPE_MAPPING = {
    "string": str,
    "integer": int,
    "number": float,
    "boolean": bool,
    "array": list,
    "object": dict,
    "null": type(None),
}


# Max nesting depth for schema->model recursion. Generated API schemas are
# shallow (a few levels); the cap only exists to bound pathological / cyclic
# schemas — past it we fall back to the plain-dict mapping.
_MAX_SCHEMA_DEPTH = 8


def _is_union_node(node: Dict[str, Any]) -> bool:
  """True when a schema node expresses its type through a union construct.

  Union nodes may omit `type` or express it as a list. Treating a missing
  type as `string` can reject valid object arguments before dispatch, such
  as array items defined through `anyOf` request-object schemas.
  """
  if not isinstance(node, dict):
    return False
  if any(k in node for k in ("anyOf", "oneOf", "allOf", "$ref")):
    return True
  # JSON Schema also allows a list of types, e.g. {"type": ["null", "object"]}.
  return isinstance(node.get("type"), list)


def _py_type_for(
    name: str, field_props: Dict[str, Any], depth: int
) -> Type[Any]:
  """Resolve one property's JSON-schema type to a Python/Pydantic type.

  Recurses into nested objects and arrays-of-objects so that Pydantic's normal
  coercion (e.g. float `0.0` -> int `0`; gold-trajectory arguments store every
  number as a float) applies at every depth, not just the top level.
  Without nested conversion, numeric values in plain dictionaries can reach
  strict connector models without the required coercion.

  Union constructs (`anyOf`/`oneOf`/`allOf`/`$ref`/type-arrays) resolve to a
  PERMISSIVE `Any` rather than a narrower guessed type. A front adapter must
  never reject an argument the canonical schema accepts; the service's own
  model remains the authority on validity.
  """
  # A union node has no single `type`; resolve permissively instead of
  # letting the "string" default below turn it into the wrong type.
  if _is_union_node(field_props):
    return Any

  field_type_str = field_props.get("type", "string")
  py_type: Type[Any]
  if depth < _MAX_SCHEMA_DEPTH:
    if field_type_str == "object" and (
        "properties" in field_props or "additionalProperties" in field_props
    ):
      py_type = json_schema_to_pydantic(name, field_props, depth + 1)
    elif field_type_str == "array":
      items = field_props.get("items", {})
      py_type = List[_py_type_for(f"{name}_item", items, depth + 1)]
    else:
      py_type = TYPE_MAPPING.get(field_type_str, Any)
  elif field_type_str == "array":
    py_type = List[Any]
  else:
    py_type = TYPE_MAPPING.get(field_type_str, Any)

  if field_props.get("nullable") is True:
    return Optional[py_type]
  return py_type


def json_schema_to_pydantic(
    name: str, schema: Dict[str, Any], depth: int = 0
) -> Type[Any]:
  """Dynamically create a Pydantic model from a JSON schema subset.

  Schemas without `properties` (typically zero-arg tools) fall back to
  Dict[str, Any]; the handler side must accept the resulting plain dict
  (see params_to_kwargs). Nested objects/arrays-of-objects are converted to
  nested submodels (see _py_type_for) so numeric coercion applies at all depths.

  Generated models preserve, rather than silently discard, undeclared fields.
  This layer is a transport/coercion adapter; the connector's own input model is
  the authority on whether an extra field is valid. Dropping an unknown nested
  criterion here can broaden a request before the connector sees it (for
  example ``{"TaskSubtype": "Call"}`` becoming an empty Salespower criteria
  object and querying every task). ``extra="allow"`` keeps the original field
  available for the canonical connector to accept or reject consistently on
  the REST/MCP and in-process paths.
  """
  if not schema:
    return Dict[str, Any]

  properties = schema.get("properties")
  additional_properties = schema.get("additionalProperties", None)
  if (
      properties is None
      and additional_properties is not False
      and not isinstance(additional_properties, dict)
  ):
    return Dict[str, Any]

  fields = {}
  required_fields = set(schema.get("required", []))

  for field_name, field_props in (properties or {}).items():
    py_type = _py_type_for(f"{name}_{field_name}", field_props, depth)

    description = field_props.get("description", "")

    # Pydantic field names cannot start with "_": rename the field and keep
    # the original schema name as the alias so the wire format is unchanged.
    safe_field_name = field_name
    if field_name.startswith("_"):
      safe_field_name = field_name.lstrip("_")
      while safe_field_name in fields:
        safe_field_name += "_"

    if field_name in required_fields:
      field_info = Field(..., description=description, alias=field_name)
    else:
      field_info = Field(None, description=description, alias=field_name)

    fields[safe_field_name] = (
        Optional[py_type] if field_name not in required_fields else py_type,
        field_info,
    )

  # JSON Schema permits arbitrary extra keys by default. Preserve that default
  # and the explicit ``true`` form. An explicit ``false`` is the sole case in
  # which this transport model rejects extras before connector dispatch.
  model_config = ConfigDict(
      extra="forbid" if additional_properties is False else "allow"
  )

  # For Dict[str, T]-style objects, validate/coerce every dynamic value while
  # retaining its original key. Pydantic v2 gives ``__pydantic_extra__`` this
  # documented role when an ``extra='allow'`` model annotates the field.
  if isinstance(additional_properties, dict):
    extra_value_type = (
        Any
        if not additional_properties
        else _py_type_for(
            f"{name}_additional_property",
            additional_properties,
            depth + 1,
        )
    )
    fields["__pydantic_extra__"] = (
        Dict[str, extra_value_type],
        Field(init=False),
    )

  return create_model(
      name,
      __config__=model_config,
      **fields,
  )


def tool_error_text(exc: Exception) -> str:
  """Render a tool exception the way the in-process agent path does.

  The bare harness agent runs tools via
  multiverse.utils.model_utils.execute_func, which CATCHES
  any exception and hands the model this exact string as the tool result. The
  harness servers reuse it so the end-user harness agent sees the SAME error observation
  instead of an HTTP 500 / MCP error object. Pinned by
  tests/unittests/multiverse/tool_server/test_harness_server.py.
  """
  return (
      "An error occurred while executing the function:"
      f" {str({type(exc).__name__: str(exc)})}."
  )


def params_to_kwargs(params: Any) -> Dict[str, Any]:
  """Convert a request body (Pydantic model or plain dict) to call kwargs.

  - Plain dict: tools whose schema has no `properties` get the Dict[str, Any]
    fallback from json_schema_to_pydantic — it has neither model_dump nor
    .dict(), so it must pass through as-is.
  - by_alias=True so a param whose Pydantic field needs a different name
    (e.g. `_include` → field `include`, alias `_include`) is dumped back
    under its ORIGINAL schema name; without it the function is called
    `func(include=...)` instead of `func(_include=...)`. No-op for normal
    params (alias == field name).
  """
  if isinstance(params, dict):
    return params
  if hasattr(params, "model_dump"):  # Pydantic v2
    return params.model_dump(exclude_unset=True, by_alias=True)
  return params.dict(exclude_unset=True, by_alias=True)  # Pydantic v1


# --- Tool discovery ----------------------------------------------------------
# serve_apis (playground) and serve_harness (per-sample harness) both expose
# API-package functions as endpoints. Two questions have two different answers:
#
#   What the agent SEES (the function declaration / FD): the committed
#   Schemas/<module>.json. This is the SAME artifact the bare harness agent reads,
#   so the end-user harness agent and the bare harness agent see byte-identical FDs —
#   including the hand-minified gridwell_sheets/gridwell_chat/gridwell_slides/messages
#   schemas (whose .json is a deliberately trimmed subset of the code's
#   @tool_spec). Serving the code's full `.spec` instead would let the harness
#   agent see fields the bare harness agent never does (and burn far more tokens on
#   those minified services).
#
#   What EXECUTES: the real Python function, bound via the package's
#   `_function_map` ({public_name: "module.func"}) in its __init__.py — exactly
#   what the schema generator (Scripts/FCSpec.py) reads. The map key IS the
#   public tool name (== the JSON tool name) and the fqn points straight at the
#   defining submodule, so the binding cannot drift from the generated schema.
#
# A package WITHOUT a `_function_map` is deliberately not served: the schema
# generator skips it too (it hard-requires the map), so it has no
# Schemas/<module>.json and the bare harness agent never sees it. (Only
# `common_utils`, shared infra, lacks one.) If a *servable* package's JSON is
# missing/unreadable we raise — never silently serve the code's `.spec`, which
# would diverge from the bare harness agent (all services ship a JSON, so this is a
# misconfiguration guard, not an expected path).


def _resolve_function_map(mod_name: str) -> Optional[Dict[str, Any]]:
  """Canonical {public_name: callable} from a package's `_function_map`.

  Returns None when the package exposes no usable `_function_map` (it is then
  not a servable toolset). Entries whose target can't be imported, or whose
  function carries no `.spec`, are dropped with a warning — mirroring the
  schema generator, which skips the same functions.
  """
  pkg = importlib.import_module(mod_name)
  fmap = getattr(pkg, "_function_map", None)
  if not isinstance(fmap, dict) or not fmap:
    return None
  tools: Dict[str, Any] = {}
  for public_name, fqn in fmap.items():
    try:
      module_path, func_name = str(fqn).rsplit(".", 1)
      func = getattr(importlib.import_module(module_path), func_name)
    except Exception as e:  # noqa: BLE001 - import paths vary; log and skip
      logger.warning(
          "discover: %s._function_map['%s'] -> %s did not resolve: %s",
          mod_name,
          public_name,
          fqn,
          e,
      )
      continue
    if not isinstance(getattr(func, "spec", None), dict):
      logger.warning(
          "discover: %s.%s (%s) has no .spec; skipping",
          mod_name,
          public_name,
          fqn,
      )
      continue
    tools[public_name] = func
  return tools


def _default_schemas_dir(api_root: str) -> Optional[str]:
  """Locate the committed Schemas/ dir relative to an APIs root (mirrors
  serve_harness.init_sample): <content>/Schemas where <content> is the parent
  of `<content>/APIs`."""
  if not api_root:
    return None
  root = api_root.rstrip("/")
  content_dir = os.path.dirname(root) if root.endswith("APIs") else root
  return os.path.join(content_dir, "Schemas")


def _load_committed_schema(
    mod_name: str, schemas_dir: str
) -> Optional[List[Dict]]:
  """The committed Schemas/<mod>.json as a list of {name, description,
  parameters} FDs, or None if the file is absent/unreadable."""
  path = os.path.join(schemas_dir, f"{mod_name}.json")
  if not os.path.isfile(path):
    return None
  try:
    with open(path) as f:
      data = json.load(f)
  except (OSError, ValueError) as e:
    logger.warning("discover: could not read %s: %s", path, e)
    return None
  return data if isinstance(data, list) else list(data.values())


def discover_tools_from_code(
    api_root: str, modules: List[str], schemas_dir: Optional[str] = None
) -> Dict[str, Dict[str, Any]]:
  """{toolset: {tool_name: {"func": callable, "spec": dict}}}.

  The served `spec` (the FD the agent sees) comes from the committed
  Schemas/<mod>.json — identical to what the bare harness agent reads — while
  `func` is the real Python callable bound via the package's `_function_map`.
  `tool_name` is the canonical public name (the JSON tool name == the
  `_function_map` key); the served full name is `f"{toolset}_{tool_name}"`.
  Raises FileNotFoundError if a servable package (one with a `_function_map`)
  has no committed JSON — it is never served from the code's `@tool_spec`,
  which would silently diverge from the bare harness agent. See the section comment.
  """
  if api_root and api_root not in sys.path and os.path.isdir(api_root):
    sys.path.insert(0, api_root)
  if schemas_dir is None:
    schemas_dir = _default_schemas_dir(api_root)

  discovered: Dict[str, Dict[str, Any]] = {}
  for mod_name in modules:
    try:
      funcs = _resolve_function_map(mod_name)
    except Exception as e:  # noqa: BLE001
      logger.warning("discover: could not load tools from %s: %s", mod_name, e)
      continue

    if funcs is None:
      logger.info(
          "discover: %s has no _function_map; not a servable toolset, skipping",
          mod_name,
      )
      continue
    if not funcs:
      logger.warning("discover: %s._function_map produced no tools", mod_name)
      continue

    fds = _load_committed_schema(mod_name, schemas_dir) if schemas_dir else None
    if fds is None:
      raise FileNotFoundError(
          f"No committed schema for servable package {mod_name!r} (looked in"
          f" schemas_dir={schemas_dir!r}). The FD served to the end-user"
          " harness agent must match the bare harness agent's"
          f" Schemas/{mod_name}.json — refusing to fall back to the code's"
          " @tool_spec, which would silently diverge. Regenerate schemas or"
          " pass a correct schemas_dir."
      )

    # Committed JSON is the source of truth for the served FD; bind each to its
    # function via the _function_map.
    toolset: Dict[str, Any] = {}
    for item in fds:
      tool_name = item.get("name")
      func = funcs.get(tool_name)
      if func is None:
        logger.warning(
            "discover: %s.%s is in the schema but has no _function_map binding;"
            " not served",
            mod_name,
            tool_name,
        )
        continue
      toolset[tool_name] = {"func": func, "spec": dict(item)}

    if toolset:
      discovered[mod_name] = toolset
      logger.info("discover: %d tools in %s", len(toolset), mod_name)

  return discovered
