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

"""Exact filesystem-capability policy shared by MultiVerse transports."""

# Python package owner: multiverse.tool_server.

from __future__ import annotations

import copy
from dataclasses import dataclass
import inspect
import os
import posixpath
import secrets
import stat
from typing import Any
from typing import Literal
from typing import Mapping

DEFAULT_AGENT_FILE_ROOT = "/tmp/multiverse-agent-files"

# These exact schema arguments are dereferenced by MultiVerse implementations.
# Every other argument, even one with a path-like name, is ordinary data.
APPROVED_FILESYSTEM_ARGUMENTS = {
    "/docfluence/create_content_attachments": ("/file",),
    "/docfluence/update_attachment_data": ("/file",),
    "/gridwell_drive/create_file_or_folder": ("/media_body/filePath",),
    "/gridwell_drive/update_file_metadata_or_content": (
        "/media_body/filePath",
    ),
    "/slick/upload_file": ("/file_path",),
    "/whatsup/send_audio_message": ("/media_path",),
    "/whatsup/send_file": ("/media_path",),
    "/zira/add_attachment": ("/file_path",),
}


@dataclass(frozen=True)
class ProducerSpec:
  """How an audited tool route makes a local file available to later tools."""

  mode: Literal[
      "scratch_cwd",
      "scratch_path",
      "rehome_result",
      "inline_content",
      "remote_reference",
  ]
  pointer: str | None = None
  source_root: str | None = None


# Complete inventory of public MultiVerse routes that create a real local file.
# Zira writes a relative filename after MultiVerse has changed cwd to the
# per-sample scratch root. WhatsUp instead returns a path beneath a
# connector-owned cache, so that exact result pointer must be re-homed.
FILESYSTEM_PRODUCERS = {
    "/zira/download_attachment": ProducerSpec(mode="scratch_cwd"),
    "/whatsup/download_media": ProducerSpec(
        mode="rehome_result",
        pointer="/file_path",
        source_root=posixpath.join(
            os.path.expanduser("~"), ".whatsup_simulation_media_cache"
        ),
    ),
}

# Execution policy for the subset of producers whose returned paths name
# connector-owned files outside the shared scratch volume.
# A later filesystem-consuming tool must never dereference those server-local
# paths directly: doing so would also admit paths such as
# /content/tool_use_metadata.json or /proc/1/environ.
APPROVED_FILESYSTEM_RESULTS = {
    route: ((spec.pointer, spec.source_root),)
    for route, spec in FILESYSTEM_PRODUCERS.items()
    if spec.mode == "rehome_result"
    and spec.pointer is not None
    and spec.source_root is not None
}

# These connectors persist the supplied path in their simulated database.
# They must read from the immutable broker copy without making that private,
# short-lived execution path part of benchmark-visible state.
_PERSISTED_FILESYSTEM_ROUTES = frozenset({
    "/whatsup/send_audio_message",
    "/whatsup/send_file",
})


def prepare_agent_file_root(raw_root: str) -> str:
  if not isinstance(raw_root, str) or not raw_root.startswith("/"):
    raise RuntimeError("MultiVerse agent file root must be absolute")
  root = posixpath.normpath(raw_root)
  if root == "/":
    raise RuntimeError("MultiVerse agent file root may not be filesystem root")
  os.makedirs(root, mode=0o700, exist_ok=True)
  metadata = os.lstat(root)
  if not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
    raise RuntimeError("MultiVerse agent file root must be a real directory")
  os.chmod(root, 0o700)
  return root


def activate_agent_file_root(raw_root: str) -> str:
  """Use the confined per-sample root for relative MultiVerse file outputs.

  Some MultiVerse producer tools intentionally write a downloaded file using a
  relative filename.  Their output must land in the same per-sample volume
  from which filesystem-consuming tools are allowed to read.  Activate the
  root only after API modules and sample state have loaded, so repository and
  database discovery retain their original working-directory semantics.
  """
  root = prepare_agent_file_root(raw_root)
  os.chdir(root)
  return root


def _normalize_file_value(value: object, allowed_root: str) -> object:
  if value is None:
    return None
  if isinstance(value, list):
    return [_normalize_file_value(item, allowed_root) for item in value]
  if not isinstance(value, str):
    raise ValueError("filesystem tool arguments must be strings")
  if not value or "\x00" in value or "\\" in value:
    raise ValueError("filesystem tool arguments are invalid")
  if ".." in value.split("/"):
    raise ValueError("path traversal is not allowed")
  normalized = posixpath.normpath(
      value if value.startswith("/") else posixpath.join(allowed_root, value)
  )
  if normalized != allowed_root and not normalized.startswith(
      allowed_root + "/"
  ):
    raise ValueError("filesystem arguments must stay inside the scratch root")
  if normalized == allowed_root:
    raise ValueError("filesystem arguments must name a scratch file")
  resolved = os.path.realpath(normalized)
  if resolved != allowed_root and not resolved.startswith(allowed_root + "/"):
    raise ValueError("filesystem arguments may not escape through a symlink")
  return normalized


def _pointer_segments(pointer: str) -> tuple[str, ...]:
  if not pointer.startswith("/") or pointer == "/":
    raise RuntimeError("filesystem policy contains an invalid pointer")
  return tuple(pointer[1:].split("/"))


def normalize_route_filesystem_arguments(
    route: str,
    arguments: dict[str, Any],
    allowed_root: str,
    policy: Mapping[str, tuple[str, ...]] = APPROVED_FILESYSTEM_ARGUMENTS,
) -> None:
  """Normalize only audited JSON pointers for one exact MultiVerse route."""

  def normalize_at_pointer(value: object, segments: tuple[str, ...]) -> object:
    if not segments:
      return _normalize_file_value(value, allowed_root)
    if isinstance(value, list):
      return [normalize_at_pointer(item, segments) for item in value]
    if not isinstance(value, dict) or segments[0] not in value:
      return value
    value[segments[0]] = normalize_at_pointer(value[segments[0]], segments[1:])
    return value

  for pointer in policy.get(route, ()):
    normalize_at_pointer(arguments, _pointer_segments(pointer))


def _open_regular_file_beneath(path: str, allowed_root: str) -> int:
  """Open a regular file through no-symlink directory descriptors."""
  relative = posixpath.relpath(path, allowed_root)
  parts = relative.split("/")
  if not parts or any(part in {"", ".", ".."} for part in parts):
    raise ValueError("filesystem arguments must name a scratch file")

  directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
  current_fd = os.open(allowed_root, directory_flags)
  try:
    for part in parts[:-1]:
      next_fd = os.open(part, directory_flags, dir_fd=current_fd)
      os.close(current_fd)
      current_fd = next_fd
    file_fd = os.open(
        parts[-1],
        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
        dir_fd=current_fd,
    )
  except OSError as error:
    raise ValueError(
        "filesystem argument could not be opened safely"
    ) from error
  finally:
    os.close(current_fd)

  metadata = os.fstat(file_fd)
  if not stat.S_ISREG(metadata.st_mode):
    os.close(file_fd)
    raise ValueError("filesystem arguments must name a regular file")
  return file_fd


def _prepare_broker_root(allowed_root: str) -> str:
  broker_root = allowed_root + ".broker"
  try:
    os.mkdir(broker_root, 0o700)
  except FileExistsError:
    metadata = os.lstat(broker_root)
    if not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
      raise RuntimeError("MultiVerse file broker root is unsafe")
  os.chmod(broker_root, 0o700)
  return broker_root


def _copy_regular_file_to_broker(path: str, allowed_root: str) -> str:
  source_fd = _open_regular_file_beneath(path, allowed_root)
  broker_root = _prepare_broker_root(allowed_root)
  broker_fd = os.open(broker_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
  token = secrets.token_hex(16)
  destination_dir = posixpath.join(broker_root, token)
  destination_path = posixpath.join(destination_dir, posixpath.basename(path))
  destination_fd = None
  try:
    os.mkdir(token, 0o700, dir_fd=broker_fd)
    directory_fd = os.open(
        token,
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
        dir_fd=broker_fd,
    )
    try:
      destination_fd = os.open(
          posixpath.basename(path),
          os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
          0o600,
          dir_fd=directory_fd,
      )
    finally:
      os.close(directory_fd)

    while True:
      chunk = os.read(source_fd, 1024 * 1024)
      if not chunk:
        break
      view = memoryview(chunk)
      while view:
        written = os.write(destination_fd, view)
        view = view[written:]
    os.fchmod(destination_fd, 0o400)
    return destination_path
  except Exception:
    try:
      os.unlink(destination_path)
    except OSError:
      pass
    try:
      os.rmdir(destination_dir)
    except OSError:
      pass
    raise
  finally:
    if destination_fd is not None:
      os.close(destination_fd)
    os.close(source_fd)
    os.close(broker_fd)


def _copy_producer_file_to_scratch(
    path: str, producer_root: str, allowed_root: str
) -> str:
  """Copy one exact producer-owned regular file into per-sample scratch."""
  normalized = _normalize_file_value(path, producer_root)
  if not isinstance(normalized, str):  # pragma: no cover - type narrowed above
    raise ValueError("producer filesystem results must be strings")
  source_fd = _open_regular_file_beneath(normalized, producer_root)
  root_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
  root_fd = None
  destination_fd = None
  destination_name = None
  try:
    root_fd = os.open(allowed_root, root_flags)
    root_metadata = os.fstat(root_fd)
    suffix = posixpath.splitext(posixpath.basename(normalized))[1]
    if len(suffix) > 64 or any(mark in suffix for mark in ("/", "\\", "\x00")):
      suffix = ""
    destination_name = f".multiverse-download-{secrets.token_hex(16)}{suffix}"
    destination_fd = os.open(
        destination_name,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
        0o600,
        dir_fd=root_fd,
    )

    while True:
      chunk = os.read(source_fd, 1024 * 1024)
      if not chunk:
        break
      view = memoryview(chunk)
      while view:
        written = os.write(destination_fd, view)
        if written <= 0:  # pragma: no cover - defensive kernel contract check
          raise OSError("producer file copy made no progress")
        view = view[written:]

    # The MultiVerse server commonly runs as root while the shared scratch
    # volume belongs to the sandbox uid.  Preserve that ownership so the
    # returned path is actually usable by both the model and later tools.
    destination_metadata = os.fstat(destination_fd)
    if (
        destination_metadata.st_uid != root_metadata.st_uid
        or destination_metadata.st_gid != root_metadata.st_gid
    ):
      os.fchown(destination_fd, root_metadata.st_uid, root_metadata.st_gid)
    os.fchmod(destination_fd, 0o600)
    return posixpath.join(allowed_root, destination_name)
  except Exception:
    if root_fd is not None and destination_name is not None:
      try:
        os.unlink(destination_name, dir_fd=root_fd)
      except OSError:
        pass
    raise
  finally:
    if destination_fd is not None:
      os.close(destination_fd)
    if root_fd is not None:
      os.close(root_fd)
    os.close(source_fd)


def materialize_route_filesystem_result(
    route: str,
    result: object,
    allowed_root: str,
    policy: Mapping[str, tuple[tuple[str, str], ...]] | None = None,
) -> object:
  """Re-home audited producer file results into the per-sample scratch root.

  A connector may return a relative path or an absolute path beneath scratch.
  Those paths are validated in place.  Any other absolute path is copied only
  when it remains beneath the exact connector-owned cache root named by the
  route policy.
  """
  if policy is None:
    policy = APPROVED_FILESYSTEM_RESULTS
  records = policy.get(route, ())
  if not records:
    return result
  materialized = copy.deepcopy(result)
  created_paths: list[str] = []

  def materialize_at_pointer(
      value: object, segments: tuple[str, ...], producer_root: str
  ) -> object:
    if not segments:
      if value is None:
        return None
      if isinstance(value, list):
        return [
            materialize_at_pointer(item, (), producer_root) for item in value
        ]
      if not isinstance(value, str):
        raise ValueError("producer filesystem results must be strings")
      if not value or "\x00" in value or "\\" in value:
        raise ValueError("producer filesystem results are invalid")

      normalized_scratch = posixpath.normpath(
          value
          if value.startswith("/")
          else posixpath.join(allowed_root, value)
      )
      if normalized_scratch != allowed_root and normalized_scratch.startswith(
          allowed_root + "/"
      ):
        normalized_scratch = _normalize_file_value(value, allowed_root)
        if not isinstance(normalized_scratch, str):  # pragma: no cover
          raise ValueError("producer filesystem results must be strings")
        validation_fd = _open_regular_file_beneath(
            normalized_scratch, allowed_root
        )
        os.close(validation_fd)
        return normalized_scratch

      if not value.startswith("/"):
        raise ValueError("producer filesystem results must name a scratch file")
      copied_path = _copy_producer_file_to_scratch(
          value, producer_root, allowed_root
      )
      created_paths.append(copied_path)
      return copied_path

    if isinstance(value, list):
      return [
          materialize_at_pointer(item, segments, producer_root)
          for item in value
      ]
    if not isinstance(value, dict) or segments[0] not in value:
      return value
    value[segments[0]] = materialize_at_pointer(
        value[segments[0]], segments[1:], producer_root
    )
    return value

  try:
    for pointer, producer_root in records:
      materialize_at_pointer(
          materialized, _pointer_segments(pointer), producer_root
      )
  except Exception:
    for created_path in reversed(created_paths):
      try:
        os.unlink(created_path)
      except OSError:
        pass
    raise
  return materialized


def prepare_route_filesystem_arguments(
    route: str,
    arguments: dict[str, Any],
    allowed_root: str,
    policy: Mapping[str, tuple[str, ...]] = APPROVED_FILESYSTEM_ARGUMENTS,
) -> tuple[dict[str, Any], list[str]]:
  """Replace admitted file paths with immutable, server-owned copies.

  Returns the normalized semantic arguments for trusted logging plus the exact
  broker paths the caller must clean up after the synchronous API call.
  """
  normalize_route_filesystem_arguments(route, arguments, allowed_root, policy)
  semantic_arguments = copy.deepcopy(arguments)
  brokered_paths: list[str] = []

  def broker_at_pointer(value: object, segments: tuple[str, ...]) -> object:
    if not segments:
      if value is None:
        return None
      if isinstance(value, list):
        return [broker_at_pointer(item, ()) for item in value]
      if not isinstance(value, str):
        raise ValueError("filesystem tool arguments must be strings")
      brokered = _copy_regular_file_to_broker(value, allowed_root)
      brokered_paths.append(brokered)
      return brokered
    if isinstance(value, list):
      return [broker_at_pointer(item, segments) for item in value]
    if not isinstance(value, dict) or segments[0] not in value:
      return value
    value[segments[0]] = broker_at_pointer(value[segments[0]], segments[1:])
    return value

  try:
    for pointer in policy.get(route, ()):
      broker_at_pointer(arguments, _pointer_segments(pointer))
  except Exception:
    cleanup_brokered_files(brokered_paths)
    raise
  return semantic_arguments, brokered_paths


def _values_at_pointer(value: object, segments: tuple[str, ...]) -> list:
  if not segments:
    if isinstance(value, list):
      return [
          item for member in value for item in _values_at_pointer(member, ())
      ]
    return [value]
  if isinstance(value, list):
    return [
        item
        for member in value
        for item in _values_at_pointer(member, segments)
    ]
  if not isinstance(value, dict) or segments[0] not in value:
    return []
  return _values_at_pointer(value[segments[0]], segments[1:])


def _restore_path_references(
    value: object, replacements: list[tuple[str, str]]
) -> int:
  if isinstance(value, dict):
    replaced = 0
    for key, member in value.items():
      if isinstance(member, str):
        for brokered, semantic in replacements:
          if member == brokered or member.startswith(
              posixpath.dirname(brokered) + "/"
          ):
            value[key] = semantic
            replaced += 1
            break
      else:
        replaced += _restore_path_references(member, replacements)
    return replaced
  if isinstance(value, list):
    replaced = 0
    for index, member in enumerate(value):
      if isinstance(member, str):
        for brokered, semantic in replacements:
          if member == brokered or member.startswith(
              posixpath.dirname(brokered) + "/"
          ):
            value[index] = semantic
            replaced += 1
            break
      else:
        replaced += _restore_path_references(member, replacements)
    return replaced
  return 0


def _restore_database_path_references(
    database: object, replacements: list[tuple[str, str]]
) -> int:
  if isinstance(database, (dict, list)):
    return _restore_path_references(database, replacements)

  items = getattr(database, "items", None)
  if not callable(items) or not hasattr(database, "__setitem__"):
    raise RuntimeError(
        "filesystem-persisting connector database is unavailable"
    )

  replaced = 0
  for key, member in list(items()):
    if isinstance(member, str):
      for brokered, semantic in replacements:
        if member == brokered or member.startswith(
            posixpath.dirname(brokered) + "/"
        ):
          database[key] = semantic
          replaced += 1
          break
    else:
      replaced += _restore_path_references(member, replacements)
  return replaced


def restore_persisted_filesystem_arguments(
    route: str,
    func: object,
    execution_arguments: dict[str, Any],
    semantic_arguments: dict[str, Any],
    policy: Mapping[str, tuple[str, ...]] = APPROVED_FILESYSTEM_ARGUMENTS,
) -> int:
  """Keep private broker paths out of connector-persisted final state.

  WhatsUp stores ``media_path`` in its simulated DB.  Its tool must receive
  the immutable broker copy for the duration of the call, but the durable
  state must retain the normalized per-sample scratch path.  Converted audio
  derivatives live beside the broker copy, so any reference beneath that
  one-use directory maps back to the same semantic input path.

  Returns the number of exact DB values repaired.  Other routes are a no-op.
  """
  if route not in _PERSISTED_FILESYSTEM_ROUTES:
    return 0

  replacements = []
  for pointer in policy.get(route, ()):
    segments = _pointer_segments(pointer)
    execution_values = _values_at_pointer(execution_arguments, segments)
    semantic_values = _values_at_pointer(semantic_arguments, segments)
    for brokered, semantic in zip(execution_values, semantic_values):
      if isinstance(brokered, str) and isinstance(semantic, str):
        replacements.append((brokered, semantic))
  if not replacements:
    return 0

  underlying = inspect.unwrap(func)
  connector_db = getattr(underlying, "__globals__", {}).get("DB")
  return _restore_database_path_references(connector_db, replacements)


def cleanup_brokered_files(paths: list[str]) -> None:
  """Delete broker files and same-directory derivatives from one call."""
  cleaned_directories = set()
  for path in reversed(paths):
    try:
      os.unlink(path)
    except OSError:
      pass
    directory = posixpath.dirname(path)
    if directory in cleaned_directories:
      continue
    cleaned_directories.add(directory)
    directory_fd = None
    try:
      directory_fd = os.open(
          directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
      )
      for name in os.listdir(directory_fd):
        metadata = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        if not stat.S_ISDIR(metadata.st_mode):
          os.unlink(name, dir_fd=directory_fd)
    except OSError:
      pass
    finally:
      if directory_fd is not None:
        os.close(directory_fd)
    try:
      os.rmdir(directory)
    except OSError:
      pass
