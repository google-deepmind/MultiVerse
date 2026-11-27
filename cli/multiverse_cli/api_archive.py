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

"""File list and reproducible archive of an API release folder.

An API release is the set of files that its `SHA256SUMS` names. This module
reads that list, packs exactly those files into `content.tar` for Docker image
builds, and rewrites the list and the manifests after an intended change. The
archive bytes depend only on the listed paths and the file contents, so the
archive SHA-256 identifies the release.

Keep this module dependency-free: workflows build an archive before any
package is installed.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
from pathlib import PurePosixPath
import re
import sys
import tarfile
import tempfile
from typing import NamedTuple

from multiverse_cli.release import api_content_path
from multiverse_cli.release import api_runtime_directory
from multiverse_cli.release import get_api_version
from multiverse_cli.release import SUPPORTED_API_VERSIONS

ARCHIVE_NAME = "content.tar"
FILE_LIST_NAME = "SHA256SUMS"
MANIFEST_NAME = "manifest.json"

# Names beside the release files that describe or derive from them.
_METADATA_NAMES = frozenset({ARCHIVE_NAME, FILE_LIST_NAME, MANIFEST_NAME})
_RESERVED_NAMES = _METADATA_NAMES | {".multiverse-runtime.json"}
_GENERATED_DIRECTORIES = frozenset({"__pycache__", ".pytest_cache"})
_GENERATED_SUFFIXES = (".pyc", ".pyo")
_TEMPORARY_PREFIX = f".{ARCHIVE_NAME}."
_SHA256 = re.compile(r"[0-9a-f]{64}")
_CHUNK_BYTES = 1 << 20


class ApiReleaseError(ValueError):
  """A release folder does not hold what its file list describes."""


class ArchiveIdentity(NamedTuple):
  """SHA-256 and size of a release archive, and the SHA-256 of each file."""

  sha256: str
  size: int
  files: dict[str, str]


class _DigestWriter:
  """Hashes the bytes written to it and optionally forwards them."""

  def __init__(self, target=None):
    self._digest = hashlib.sha256()
    self._target = target
    self.size = 0

  def write(self, data) -> int:
    self._digest.update(data)
    self.size += len(data)
    if self._target is not None:
      self._target.write(data)
    return len(data)

  def tell(self) -> int:
    return self.size

  def hexdigest(self) -> str:
    return self._digest.hexdigest()


class _DigestReader:
  """Hashes the bytes read through it."""

  def __init__(self, source):
    self._digest = hashlib.sha256()
    self._source = source

  def read(self, size=-1) -> bytes:
    data = self._source.read(size)
    self._digest.update(data)
    return data

  def hexdigest(self) -> str:
    return self._digest.hexdigest()


def _checked_name(name: str, source: Path) -> str:
  path = PurePosixPath(name)
  if (
      not path.parts
      or "\\" in name
      or path.is_absolute()
      or path.as_posix() != name
      or ".." in path.parts
      or name in _RESERVED_NAMES
  ):
    raise ApiReleaseError(f"Unsafe or reserved path {name!r} in {source}")
  return name


def read_file_list(release: str | os.PathLike[str]) -> dict[str, str]:
  """Return every listed release file with its recorded SHA-256."""
  source = Path(release) / FILE_LIST_NAME
  try:
    lines = source.read_text(encoding="utf-8").splitlines()
  except (OSError, ValueError) as error:
    raise ApiReleaseError(
        f"Could not read API release file list {source}: {error}"
    ) from error
  files = {}
  for line in lines:
    digest, separator, name = line.partition("  ")
    if not separator or not _SHA256.fullmatch(digest):
      raise ApiReleaseError(f"Malformed line {line!r} in {source}")
    if _checked_name(name, source) in files:
      raise ApiReleaseError(f"Duplicate path {name!r} in {source}")
    files[name] = digest
  if not files:
    raise ApiReleaseError(f"API release file list {source} names no files")
  return files


def release_file(release: str | os.PathLike[str], name: str) -> Path:
  """Locate one listed file, refusing links and anything but a regular file."""
  root = Path(os.path.realpath(release))
  path = root.joinpath(*PurePosixPath(name).parts)
  if os.path.realpath(path) != str(path) or not path.is_file():
    raise ApiReleaseError(
        f"API release file is missing or not a regular file: {path}"
    )
  return path


def write_archive(release: str | os.PathLike[str], stream) -> dict[str, str]:
  """Pack the listed files into `stream`; return each file's actual SHA-256.

  Members are sorted by path and carry no owner, time or directory entries, so
  the same files always give the same bytes.
  """
  listed = read_file_list(release)
  actual = {}
  with tarfile.open(
      fileobj=stream, mode="w", format=tarfile.PAX_FORMAT
  ) as archive:
    for name in sorted(listed):
      with release_file(release, name).open("rb") as source:
        member = tarfile.TarInfo(name)
        member.size = os.fstat(source.fileno()).st_size
        member.mode = 0o644
        reader = _DigestReader(source)
        try:
          archive.addfile(member, reader)
        except OSError as error:
          raise ApiReleaseError(
              f"API release file changed while it was packed: {name}"
          ) from error
        if source.read(1):
          raise ApiReleaseError(
              f"API release file changed while it was packed: {name}"
          )
      actual[name] = reader.hexdigest()
  return actual


def archive_identity(release: str | os.PathLike[str]) -> ArchiveIdentity:
  """Compute the archive of the current files without writing it."""
  writer = _DigestWriter()
  files = write_archive(release, writer)
  return ArchiveIdentity(writer.hexdigest(), writer.size, files)


def build_archive(release: str | os.PathLike[str]) -> ArchiveIdentity:
  """Make `content.tar` hold exactly the listed files; return its identity.

  An archive that already matches is left untouched. A new one replaces it
  atomically, so a concurrent reader sees a complete archive.
  """
  root = Path(release)
  target = root / ARCHIVE_NAME
  if target.is_file() and not target.is_symlink():
    expected = archive_identity(root)
    with target.open("rb") as existing:
      current = hashlib.file_digest(existing, "sha256").hexdigest()
    if current == expected.sha256:
      return expected
  handle, temporary = tempfile.mkstemp(prefix=_TEMPORARY_PREFIX, dir=root)
  try:
    with os.fdopen(handle, "wb") as output:
      writer = _DigestWriter(output)
      files = write_archive(root, writer)
    os.chmod(temporary, 0o644)
    os.replace(temporary, target)
  finally:
    if os.path.lexists(temporary):
      os.unlink(temporary)
  return ArchiveIdentity(writer.hexdigest(), writer.size, files)


def changed_files(
    release: str | os.PathLike[str], identity: ArchiveIdentity
) -> list[str]:
  """Name the listed files whose bytes differ from their recorded SHA-256."""
  listed = read_file_list(release)
  return sorted(name for name in listed if identity.files[name] != listed[name])


def present_files(release: str | os.PathLike[str]) -> list[str]:
  """Name the files in a release folder, without metadata and caches."""
  root = Path(release)
  names = []
  for directory, directories, filenames in os.walk(root):
    directories[:] = [
        name for name in directories if name not in _GENERATED_DIRECTORIES
    ]
    relative = Path(directory).relative_to(root)
    for filename in filenames:
      name = (relative / filename).as_posix()
      if (
          name in _METADATA_NAMES
          or name.startswith(_TEMPORARY_PREFIX)
          or filename.endswith(_GENERATED_SUFFIXES)
      ):
        continue
      names.append(name)
  return sorted(names)


def release_differences(release: str | os.PathLike[str]) -> list[str]:
  """Describe every difference between a release folder and its file list."""
  root = Path(release)
  listed = read_file_list(root)
  differences = []
  for name in sorted(listed):
    try:
      with release_file(root, name).open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    except ApiReleaseError:
      differences.append(f"missing: {name}")
      continue
    if digest != listed[name]:
      differences.append(f"changed: {name}")
  differences.extend(
      f"not listed: {name}"
      for name in present_files(root)
      if name not in listed
  )
  return differences


def _write_json(path: Path, value: dict) -> None:
  path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def update_release_metadata(
    repository_root: str | os.PathLike[str] = ".",
    api_version: str | None = None,
) -> ArchiveIdentity:
  """Rewrite the file list and manifests from the files now in the folder."""
  version = get_api_version(api_version)
  runtime = Path(repository_root) / "api_runtime"
  root = Path(repository_root) / api_runtime_directory(version)
  lines = []
  for name in present_files(root):
    _checked_name(name, root)
    with release_file(root, name).open("rb") as source:
      digest = hashlib.file_digest(source, "sha256").hexdigest()
    lines.append(f"{digest}  {name}\n")
  if not lines:
    raise ApiReleaseError(f"No API release files in {root}")
  (root / FILE_LIST_NAME).write_text("".join(lines), encoding="utf-8")
  identity = archive_identity(root)
  manifest_path = root / MANIFEST_NAME
  manifest = {"format_version": 1, "api_version": version, "debranded": True}
  if manifest_path.is_file():
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
  manifest.update(
      archive=ARCHIVE_NAME,
      sha256=identity.sha256,
      bytes=identity.size,
      file_count=len(identity.files),
  )
  _write_json(manifest_path, manifest)
  catalog_path = runtime / MANIFEST_NAME
  if catalog_path.is_file():
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    entry = catalog.setdefault("versions", {}).setdefault(version, {})
    entry.update(
        manifest=f"{version}/{MANIFEST_NAME}",
        archive=f"{version}/{ARCHIVE_NAME}",
        sha256=identity.sha256,
    )
    _write_json(catalog_path, catalog)
  return identity


def _check(repository: Path, version: str) -> bool:
  root = repository / api_runtime_directory(version)
  differences = release_differences(root)
  if not differences:
    manifest = json.loads((root / MANIFEST_NAME).read_text(encoding="utf-8"))
    identity = archive_identity(root)
    if identity.sha256 != manifest.get("sha256"):
      differences.append(
          f"{MANIFEST_NAME} records archive {manifest.get('sha256')}, the"
          f" files give {identity.sha256}"
      )
  if differences:
    print(f"{version}: differs from its release", file=sys.stderr)
    for difference in differences:
      print(f"  {difference}", file=sys.stderr)
    return False
  print(f"{version}: {len(identity.files)} files match the release")
  return True


def main(argv=None) -> int:
  parser = argparse.ArgumentParser(
      prog="python -m multiverse_cli.api_archive", description=__doc__
  )
  parser.add_argument("--repository_root", type=Path, default=Path("."))
  commands = parser.add_subparsers(dest="command", required=True)
  build = commands.add_parser(
      "build", help=f"write {ARCHIVE_NAME} of one release and print its path"
  )
  build.add_argument("version", nargs="?")
  check = commands.add_parser(
      "check", help="compare release folders with their file lists"
  )
  check.add_argument("versions", nargs="*")
  update = commands.add_parser(
      "update", help="rewrite file lists and manifests from the folders"
  )
  update.add_argument("versions", nargs="*")
  arguments = parser.parse_args(argv)
  repository = arguments.repository_root
  try:
    if arguments.command == "build":
      version = get_api_version(arguments.version)
      root = repository / api_runtime_directory(version)
      manifest = json.loads((root / MANIFEST_NAME).read_text(encoding="utf-8"))
      if build_archive(root).sha256 != manifest.get("sha256"):
        print(
            f"Warning: the files of API release {version} do not give the"
            " archive that its manifest records.",
            file=sys.stderr,
        )
      print(repository / api_content_path(version))
      return 0
    versions = [
        get_api_version(version)
        for version in arguments.versions or SUPPORTED_API_VERSIONS
    ]
    if arguments.command == "check":
      return (
          0 if all([_check(repository, version) for version in versions]) else 1
      )
    for version in versions:
      identity = update_release_metadata(repository, version)
      print(
          f"{version}: {len(identity.files)} files, archive {identity.sha256}"
      )
    return 0
  except (ApiReleaseError, OSError, ValueError) as error:
    print(f"Error: {error}", file=sys.stderr)
    return 1


if __name__ == "__main__":
  raise SystemExit(main())
