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

"""Request-shape goldens and the model-field contracts behind them.

A builder output change for a shipped model changes what it sends, so bump
`runner._MODEL_BEHAVIOR_POLICY_VERSION` (older results then rerun) and
refresh the golden deliberately.
"""

from __future__ import annotations

import ast
import contextlib
import dataclasses
import io
import json
from pathlib import Path

import pytest

from multiverse.benchmark import runner
from multiverse.model_registry.model_config import ModelInfo
import multiverse.utils.model_utils as model_utils

_FIXTURE = Path(__file__).parent / "fixtures" / "request_builder_goldens.json"
_REPO = Path(__file__).resolve().parents[4]


def _builder_output(function_name: str, wire: str):
  function = getattr(model_utils, function_name)
  try:
    with contextlib.redirect_stdout(io.StringIO()):
      return json.loads(json.dumps(function(wire), default=str))
  except Exception as error:  # the fixture records errors verbatim
    return f"<{type(error).__name__}: {str(error)[:80]}>"


def test_builtin_request_builders_match_goldens():
  """Every shipped model sends exactly what the golden records."""
  golden = json.loads(_FIXTURE.read_text(encoding="utf-8"))
  mismatches = []
  for key, expected in sorted(golden.items()):
    kind, name = key.split("|", 1)
    if kind == "attr":
      actual = json.loads(json.dumps(getattr(model_utils, name), default=str))
    else:
      actual = _builder_output(kind, name)
    if actual != expected:
      mismatches.append(key)
  assert not mismatches, (
      f"request shape changed for {mismatches}; bump"
      " _MODEL_BEHAVIOR_POLICY_VERSION and refresh the golden"
  )


def test_openhands_forwards_only_model_fields():
  source = (_REPO / "multiverse/harnesses/openhands/backend.py").read_text(
      encoding="utf-8"
  )
  tree = ast.parse(source)
  forwarded = None
  for node in ast.walk(tree):
    if isinstance(node, ast.Assign) and any(
        isinstance(target, ast.Name)
        and target.id == "_OPENHANDS_MODEL_POLICY_FIELDS"
        for target in node.targets
    ):
      forwarded = {element.value for element in node.value.elts}
  assert forwarded, "model policy fields not found in the OpenHands backend"
  assert forwarded <= {field.name for field in dataclasses.fields(ModelInfo)}


def test_openrouter_litellm_registration_keeps_the_vendor():
  # conftest.py keeps LiteLLM on its offline cost map.
  litellm = pytest.importorskip("litellm")
  info = dataclasses.replace(
      runner.get_model_configuration("deepseek_v4_flash"),
      name="zz-vendor/zz-model-testonly",
  )
  key = model_utils.litellm_registration_key(info)
  assert key == "openrouter/zz-vendor/zz-model-testonly"
  saved_cost = dict(litellm.model_cost)
  saved_openrouter = set(litellm.openrouter_models)
  try:
    litellm.register_model({
        key: {
            "litellm_provider": "openrouter",
            "mode": "chat",
            "input_cost_per_token": 7e-6,
            "output_cost_per_token": 9e-6,
        }
    })
    assert "zz-vendor/zz-model-testonly" in litellm.openrouter_models
    assert "zz-model-testonly" not in litellm.openrouter_models
    assert litellm.get_model_info(key)["input_cost_per_token"] == 7e-6
  finally:
    # register_model mutates process-wide tables; restore them in place so
    # later tests and aliases of these objects see the original contents.
    litellm.model_cost.clear()
    litellm.model_cost.update(saved_cost)
    litellm.openrouter_models.clear()
    litellm.openrouter_models.update(saved_openrouter)
  openai = runner.get_model_configuration("gpt_6_astra")
  assert model_utils.litellm_registration_key(openai) == openai.name
