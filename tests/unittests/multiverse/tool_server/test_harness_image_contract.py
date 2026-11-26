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

"""Static packaging contracts for the deliberately slim harness image."""

import ast
import json
import pathlib
import shlex
import shutil
import subprocess
import sys
import sysconfig
import tempfile
from typing import Iterable
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[4]
DOCKERFILE = REPO_ROOT / "docker" / "harness.Dockerfile"
IN_REPO_PACKAGE_PREFIXES = ("multiverse", "multiverse_cli")
OPTIONAL_FALLBACK_IMPORTS = {
    (
        pathlib.Path("multiverse/tool_server/harness_server.py"),
        "multiverse.harnesses.openclaw.policy",
    ),
    # These imports are only reached by host serving. The isolated container
    # entrypoint checks below prove /content/APIs never needs the host resolver.
    (
        pathlib.Path("multiverse/tool_server/harness_server.py"),
        "multiverse_cli.runtime",
    ),
    (
        pathlib.Path("multiverse/tool_server/playground_server.py"),
        "multiverse_cli.runtime",
    ),
}


def _docker_path(value: str) -> pathlib.PurePosixPath:
  if value.startswith("./"):
    value = value[2:]
  return pathlib.PurePosixPath(value)


def _copied_python_files(
    dockerfile: pathlib.Path = DOCKERFILE,
) -> list[tuple[pathlib.Path, pathlib.PurePosixPath]]:
  """Return source and installed paths for Python files in the image."""
  copied: list[tuple[pathlib.Path, pathlib.PurePosixPath]] = []
  for raw_line in dockerfile.read_text(encoding="utf-8").splitlines():
    if not raw_line.lstrip().upper().startswith("COPY "):
      continue
    words = shlex.split(raw_line, comments=True)
    if len(words) < 3:
      raise AssertionError(f"Unsupported COPY instruction: {raw_line}")
    # A multi-stage COPY reads from an earlier image stage, not from the host
    # repository build context. Its absolute source path must never be walked
    # as if it were ``REPO_ROOT / source``.
    if any(word.startswith("--from=") for word in words[1:-1]):
      continue
    destination = _docker_path(words[-1])
    sources = [word for word in words[1:-1] if not word.startswith("--")]
    multiple_sources = len(sources) > 1
    for source_text in sources:
      source = REPO_ROOT / source_text
      if source.is_dir():
        for path in source.rglob("*.py"):
          copied.append((
              path.resolve(),
              destination / path.relative_to(source).as_posix(),
          ))
      elif source.suffix == ".py":
        installed = destination
        if multiple_sources or words[-1].endswith("/"):
          installed /= source.name
        copied.append((source.resolve(), installed))
  return copied


def _source_module_exists(module: str) -> bool:
  relative = pathlib.Path(*module.split("."))
  return (REPO_ROOT / relative).with_suffix(".py").is_file() or (
      REPO_ROOT / relative / "__init__.py"
  ).is_file()


def _installed_module(path: pathlib.PurePosixPath) -> str:
  parts = list(path.parts)
  if parts[-1] == "__init__.py":
    parts.pop()
  else:
    parts[-1] = pathlib.PurePosixPath(parts[-1]).stem
  return ".".join(parts)


def _absolute_imports(tree: ast.AST) -> Iterable[str]:
  for node in ast.walk(tree):
    if isinstance(node, ast.Import):
      yield from (alias.name for alias in node.names)
    elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
      yield node.module
      for alias in node.names:
        candidate = f"{node.module}.{alias.name}"
        if _source_module_exists(candidate):
          yield candidate


class HarnessImageImportClosureTest(unittest.TestCase):

  def test_all_repo_imports_are_copied_into_the_image(self):
    """A copied module must not import another local module left on the host.

    The image intentionally copies only the MultiVerse server and a few small
    support modules. A missing support module otherwise survives unit tests
    and crashes the freshly built container before its health check starts.
    """
    copied = _copied_python_files()
    installed_modules = {
        _installed_module(installed) for _, installed in copied
    }
    missing: list[str] = []
    for source, _ in sorted(copied):
      tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
      for module in _absolute_imports(tree):
        if not module.startswith(IN_REPO_PACKAGE_PREFIXES):
          continue
        source_relative = source.relative_to(REPO_ROOT)
        if (source_relative, module) in OPTIONAL_FALLBACK_IMPORTS:
          continue
        if module not in installed_modules:
          missing.append(f"{source_relative} imports absent module {module}")
    self.assertEqual([], missing, "\n".join(missing))

  def test_container_api_selection_does_not_import_host_runtime(self):
    """Import only the Docker COPY closure, then run each container branch.

    The subprocess cannot reach editable host packages. Only the existence of
    the archive's /content/APIs directory and the playground listener are
    simulated; module imports, argument parsing, identity checks, and API-root
    selection use the copied production code.
    """
    program = r"""
import builtins, importlib, json, os, pathlib, runpy, sys
root = pathlib.Path(sys.argv[1])
sys.path[:0] = [str(root), sys.argv[2]]
server, version = sys.argv[3:]
os.environ['MULTIVERSE_API_VERSION'] = version
os.environ['MULTIVERSE_IMAGE_API_VERSION'] = version
os.environ['MULTIVERSE_API_CONTENT_TAR'] = f'api_runtime/{version}/content.tar'
assert not (root / 'multiverse_cli/runtime.py').exists()
original_import = builtins.__import__
def container_import(name, globals=None, locals=None, fromlist=(), level=0):
    if name == 'multiverse_cli.runtime' or (
        name == 'multiverse_cli' and 'runtime' in (fromlist or ())
    ):
        raise AssertionError('Container tried to import the host API resolver')
    return original_import(name, globals, locals, fromlist, level)
builtins.__import__ = container_import
original_exists, original_isdir, original_listdir = os.path.exists, os.path.isdir, os.listdir
os.path.exists = lambda path: str(path) == '/content/APIs' or original_exists(path)
os.path.isdir = lambda path: str(path) == '/content/APIs' or original_isdir(path)
os.listdir = lambda path: [] if str(path) == '/content/APIs' else original_listdir(path)
name = 'multiverse.tool_server.' + server
if server == 'harness_server':
    module = importlib.import_module(name)
    assert pathlib.Path(module.__file__).is_relative_to(root)
    assert module.resolve_api_root(None, api_version=version) == '/content/APIs'
else:
    import uvicorn
    listeners = []
    uvicorn.run = lambda *args, **kwargs: listeners.append(kwargs)
    sys.argv = [server, '--api-version', version]
    namespace = runpy.run_module(name, run_name='__main__')
    assert pathlib.Path(namespace['__file__']).is_relative_to(root)
    assert namespace['API_ROOT'] == '/content/APIs'
    assert listeners == [{'host': '0.0.0.0', 'port': 8000}]
assert 'multiverse_cli.runtime' not in sys.modules
print(json.dumps({'server': server, 'api_version': version, 'api_root': '/content/APIs'}))
"""
    for recipe, server in (
        ("harness.Dockerfile", "harness_server"),
        ("playground.Dockerfile", "playground_server"),
    ):
      with tempfile.TemporaryDirectory(
          prefix="multiverse-image-contract-"
      ) as tmp:
        image = pathlib.Path(tmp)
        for source, installed in _copied_python_files(
            REPO_ROOT / "docker" / recipe
        ):
          self.assertFalse(installed.is_absolute())
          target = image / installed
          target.parent.mkdir(parents=True, exist_ok=True)
          shutil.copy2(source, target)
        for version in ("v1.0.0", "v1.1.0"):
          with self.subTest(recipe=recipe, version=version):
            result = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-I",
                    "-S",
                    "-c",
                    program,
                    str(image),
                    sysconfig.get_path("purelib"),
                    server,
                    version,
                ],
                cwd=image,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(
                result.returncode, 0, result.stdout + result.stderr
            )
            self.assertEqual(
                json.loads(result.stdout),
                {
                    "server": server,
                    "api_version": version,
                    "api_root": "/content/APIs",
                },
            )


if __name__ == "__main__":
  unittest.main()
