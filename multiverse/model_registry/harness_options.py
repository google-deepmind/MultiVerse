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

"""Forward harness-owned JSON options without duplicating upstream schemas.

Only MultiVerse-owned model facts, routing, and evaluation wiring are reserved.
Acceptance here does not establish support by a particular harness version.
"""

from copy import deepcopy
import math

OPTION_DESTINATIONS = {
    "opencode": "selected model provider options",
    "openclaw": "agents.defaults",
    "hermes": "profile config.yaml",
    "openhands": "LLM constructor",
}

# Normalize spelling, not values: SDKs use both snake_case and camelCase.
_SHARED = frozenset({
    "temperature",
    "defaulttemperature",
    "topp",
    "topk",
    "maxtokens",
    "maxoutputtokens",
    "maxcompletiontokens",
    "maxinputtokens",
    "contextwindow",
    "contextlength",
    "contexttokens",
    "reasoningeffort",
    "thinking",
    "reasoning",
    "thinkinglevel",
    "thinkingdefault",
    "effort",
    "thinkingconfig",
    "thinkingbudgettokens",
    "budgettokens",
    "betas",
    "supportsreasoning",
    "supportssampling",
    "supportsthinking",
    "replayreasoning",
    "inputmodalities",
    "outputmodalities",
    "cost",
    "pricing",
    "capabilityoverrides",
    "extendedthinkingbudget",
    "enableencryptedreasoning",
})
_ROUTING = frozenset({
    "model",
    "modelid",
    "models",
    "provider",
    "providers",
    "apikey",
    "apikeyenv",
    "baseurl",
    "apibase",
    "endpoint",
    "apimode",
    "api",
    "headers",
    "extraheaders",
    "defaultheaders",
    "authorization",
    "customllmprovider",
    "routing",
    "quantizations",
    "allowfallbacks",
    "modelcanonicalname",
    "awsaccesskeyid",
    "awssecretaccesskey",
    "awssessiontoken",
    "awsbedrockruntimeendpoint",
    "ollamabaseurl",
})
_WIRING = {
    "openclaw": {"workspace", "sandbox", "skills", "tools", "subagents"},
    "hermes": {"mcpservers", "tools", "terminal", "auxiliary"},
    "openhands": {"tools", "toolchoice", "messages", "stream"},
    "opencode": {"tools", "toolchoice", "messages"},
}


def _normalized(key):
  return "".join(c.lower() for c in key if c.isalnum())


def validate_options(harness, options, *, auxiliary=False, path=None):
  """Validate JSON and reserved boundaries; delegate other fields upstream."""
  path = path or f"advanced.{harness}.options"
  if harness not in OPTION_DESTINATIONS:
    raise ValueError(f"{path}: unsupported harness options destination")
  if not isinstance(options, dict):
    raise ValueError(f"{path}: expected an object")
  if harness == "openclaw":
    for key in options:
      if (
          not isinstance(key, str)
          or not key
          or not all(c.isalnum() or c in "_-" for c in key)
      ):
        raise ValueError(
            f"{path}: use nested objects, not dotted configuration paths"
        )
    if "params" in options and not isinstance(options["params"], dict):
      raise ValueError(
          f"{path}.params: expected an object to preserve routing settings"
      )

  def visit(value, location):
    if isinstance(value, dict):
      for key, child in value.items():
        if not isinstance(key, str) or not key:
          raise ValueError(f"{location}: expected non-empty string keys")
        field = f"{location}.{key}"
        normalized = _normalized(key)
        if normalized in _ROUTING:
          raise ValueError(
              f"{field}: use model identity and credential/routing settings"
          )
        if normalized in _SHARED and not (
            auxiliary and normalized == "reasoningeffort"
        ):
          raise ValueError(
              f"{field}: shared request settings belong in generation,"
              " capabilities, or pricing"
          )
        if normalized in _WIRING[harness]:
          raise ValueError(
              f"{field}: evaluation wiring is managed by the harness adapter"
          )
        visit(child, field)
    elif isinstance(value, list):
      for index, child in enumerate(value):
        visit(child, f"{location}[{index}]")
    elif value is None or type(value) in (str, bool, int):
      return
    elif type(value) is float and math.isfinite(value):
      return
    else:
      raise ValueError(f"{location}: expected a finite JSON value")

  visit(options, path)


def validate_harness_options(options):
  """Validate the projected runtime record, including Python construction."""
  if options is None:
    return
  if not isinstance(options, dict):
    raise ValueError("harness_options: expected an object")
  for harness, value in options.items():
    if harness not in {"openclaw", "hermes", "openhands"}:
      raise ValueError(
          "harness_options: unsupported destination; OpenCode uses"
          " opencode_options"
      )
    validate_options(harness, value)


def options_for(info, harness):
  """Return a separate copy so adapters cannot mutate a cached model record."""
  if info is None:
    return {}
  options = deepcopy((info.harness_options or {}).get(harness, {}))
  validate_options(harness, options)
  return options


def merge_options(defaults, options):
  """Recursively merge objects; arrays/scalars/null replace inherited values."""
  result = deepcopy(defaults)
  for key, value in options.items():
    if isinstance(value, dict) and isinstance(result.get(key), dict):
      result[key] = merge_options(result[key], value)
    else:
      result[key] = deepcopy(value)
  return result
