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

"""Regression test for MultiVerse's disabled Hermes session auto-title call."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from types import ModuleType


def test_auto_title_is_disabled_without_touching_main_agent_path(monkeypatch):
  calls = []
  title_generator = ModuleType("agent.title_generator")
  title_generator.maybe_auto_title = lambda *args, **kwargs: calls.append(
      (args, kwargs)
  )
  agent = ModuleType("agent")
  agent.__path__ = []
  agent.title_generator = title_generator
  monkeypatch.setitem(sys.modules, "agent", agent)
  monkeypatch.setitem(sys.modules, "agent.title_generator", title_generator)

  source = (
      Path(__file__).parents[4]
      / "docker/patches/hermes"
      / "multiverse_hermes_patches"
      / "disable_auto_title.py"
  )
  spec = importlib.util.spec_from_file_location(
      "_test_hermes_disable_auto_title", source
  )
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)

  result = title_generator.maybe_auto_title(
      object(), "session", "user", "assistant", []
  )
  assert result is None
  assert calls == []
  assert title_generator._multiverse_auto_title_disabled is True

  # The patch is idempotent and changes no other title-generator symbol.
  original_disabled = title_generator.maybe_auto_title
  module.install()
  assert title_generator.maybe_auto_title is original_disabled
