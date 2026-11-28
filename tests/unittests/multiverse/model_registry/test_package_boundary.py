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

"""The model registry does not import the provider clients."""

import ast
from pathlib import Path

import multiverse.model_registry

_REGISTRY_ROOT = Path(multiverse.model_registry.__file__).resolve().parent
_PROVIDERS = "multiverse.providers"


def _imported_modules(path: Path) -> set[str]:
  """Every module a file imports, at the top or inside a function."""
  names = set()
  for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
    if isinstance(node, ast.Import):
      names.update(alias.name for alias in node.names)
    elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
      names.add(node.module)
      names.update(f"{node.module}.{alias.name}" for alias in node.names)
  return names


def test_registry_does_not_import_providers():
  sources = sorted(_REGISTRY_ROOT.rglob("*.py"))
  assert sources
  offending = {
      str(path.relative_to(_REGISTRY_ROOT)): sorted(
          name
          for name in _imported_modules(path)
          if name == _PROVIDERS or name.startswith(_PROVIDERS + ".")
      )
      for path in sources
  }
  assert {path: names for path, names in offending.items() if names} == {}
