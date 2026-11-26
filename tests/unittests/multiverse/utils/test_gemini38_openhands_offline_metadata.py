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

"""The new Gemini capability must not depend on a remote metadata refresh."""

import copy
import sys
from types import ModuleType
from types import SimpleNamespace

import pytest

from multiverse.utils.model_utils import register_openhands_reasoning_replay_models


@pytest.mark.parametrize(
    "existing",
    [
        {},
        {
            "litellm_provider": "gemini",
            "mode": "chat",
            "supports_reasoning": False,
            "supports_system_messages": False,
            "input_cost_per_token": 0.000001,
            "output_cost_per_token": 0.000004,
            "max_input_tokens": 1048576,
            "custom_metadata": {"preserve": [1, 2]},
        },
    ],
)
@pytest.mark.parametrize("version", ["3.6", "3.7", "3.8"])
def test_exact_new_model_registration_preserves_metadata(
    monkeypatch, existing, version
):
  model = f"gemini/gemini-{version}-flash"
  original = copy.deepcopy(existing)
  old_entry = {"supports_reasoning": True, "input_cost_per_token": 0.000002}
  registry = {"gemini/gemini-3.5-flash": copy.deepcopy(old_entry)}
  if existing:
    registry[model] = existing
  calls = []

  def register(entries):
    calls.append(copy.deepcopy(entries))
    registry.update(entries)

  utils = ModuleType("openhands.sdk.llm.utils")
  utils.model_features = SimpleNamespace(SEND_REASONING_CONTENT_MODELS=[])
  monkeypatch.setitem(sys.modules, "openhands.sdk.llm.utils", utils)
  monkeypatch.setitem(
      sys.modules,
      "litellm",
      SimpleNamespace(model_cost=registry, register_model=register),
  )
  # The registry-wide declaration is covered by test_model_onboarding; this
  # test pins only the Gemini block's merge.
  monkeypatch.setattr(
      "multiverse.utils.model_utils.register_declared_litellm_capabilities",
      lambda *args, **kwargs: None,
  )
  register_openhands_reasoning_replay_models(model)
  register_openhands_reasoning_replay_models(model)
  for other in ("gemini/gemini-3.5-flash", "gemini/gemini-unreviewed", None):
    register_openhands_reasoning_replay_models(other)

  expected = {
      **original,
      "litellm_provider": "gemini",
      "mode": "chat",
      "supports_reasoning": True,
      "supports_system_messages": True,
  }
  assert calls == [{model: expected}, {model: expected}]
  assert registry["gemini/gemini-3.5-flash"] == old_entry
  assert registry[model] == expected
  assert existing == original
  assert utils.model_features.SEND_REASONING_CONTENT_MODELS.count(model) == 1
