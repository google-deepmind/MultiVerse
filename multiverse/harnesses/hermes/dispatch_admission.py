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

"""Trusted Hermes MultiVerse dispatch-admission records.

This file is also copied verbatim into the Hermes image as
``multiverse_hermes_patches.dispatch_admission``. Keeping writer and verifier in one
source file prevents canonical-JSON drift across the container boundary.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import stat
from typing import Any

PATH_ENV = "MULTIVERSE_HERMES_DISPATCH_ADMISSION"
NONCE_ENV = "MULTIVERSE_HERMES_DISPATCH_ADMISSION_NONCE"
TOOL_PREFIX = "mcp_multiverse_"
RECORD_TYPE = "multiverse_hermes_dispatch_admission"
RECORD_VERSION = 1
MAX_RECORD_BYTES = 4096
RECORD_FIELDS = frozenset({
    "record_type",
    "record_version",
    "stream_nonce",
    "session_id",
    "native_call_id",
    "name",
    "source_args_sha256",
    "dispatch_args_sha256",
})


def canonical_args_sha256(arguments: dict[str, Any]) -> str:
  """Return the sole canonical argument digest used on both sides."""
  if not isinstance(arguments, dict):
    raise RuntimeError("Hermes MultiVerse dispatch arguments are not an object")
  try:
    encoded = json.dumps(
        arguments,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
  except (TypeError, ValueError, UnicodeError) as error:
    raise RuntimeError(
        "Hermes MultiVerse dispatch arguments are not canonical JSON"
    ) from error
  return hashlib.sha256(encoded).hexdigest()


def _is_sha256(value: object) -> bool:
  return (
      isinstance(value, str)
      and len(value) == 64
      and all(char in "0123456789abcdef" for char in value)
  )


def validate_record(candidate: object, *, expected_nonce: str) -> dict | None:
  """Return a normalized admission record, or ``None`` when malformed."""
  if not isinstance(candidate, dict) or set(candidate) != RECORD_FIELDS:
    return None
  if (
      candidate.get("record_type") != RECORD_TYPE
      or candidate.get("record_version") != RECORD_VERSION
      or candidate.get("stream_nonce") != expected_nonce
      or not isinstance(candidate.get("session_id"), str)
      or not candidate["session_id"]
      or len(candidate["session_id"]) > 256
      or not isinstance(candidate.get("native_call_id"), str)
      or not candidate["native_call_id"]
      or len(candidate["native_call_id"]) > 512
      or not isinstance(candidate.get("name"), str)
      or not candidate["name"]
      or len(candidate["name"]) > 512
      or candidate["name"].startswith(TOOL_PREFIX)
      or not _is_sha256(candidate.get("source_args_sha256"))
      or not _is_sha256(candidate.get("dispatch_args_sha256"))
  ):
    return None
  return dict(candidate)


def write_dispatch_admission(
    function_name: str,
    function_args: dict[str, Any],
    *,
    source_args_sha256: str,
    tool_call_id: str | None,
    session_id: str | None,
) -> None:
  """Append one record immediately before final MultiVerse dispatch.

  The hook is inert in ordinary Hermes installations. Once either trusted
  environment variable is present, incomplete configuration fails closed.
  """
  if not function_name.startswith(TOOL_PREFIX):
    return
  path = os.environ.get(PATH_ENV)
  nonce = os.environ.get(NONCE_ENV)
  if path is None and nonce is None:
    return
  if (
      not isinstance(path, str)
      or not os.path.isabs(path)
      or not isinstance(nonce, str)
      or not nonce
      or not isinstance(tool_call_id, str)
      or not tool_call_id
      or not isinstance(session_id, str)
      or not session_id
      or not _is_sha256(source_args_sha256)
  ):
    raise RuntimeError(
        "invalid Hermes MultiVerse dispatch-admission configuration"
    )

  candidate = {
      "record_type": RECORD_TYPE,
      "record_version": RECORD_VERSION,
      "stream_nonce": nonce,
      "session_id": session_id,
      "native_call_id": tool_call_id,
      "name": function_name[len(TOOL_PREFIX) :],
      "source_args_sha256": source_args_sha256,
      "dispatch_args_sha256": canonical_args_sha256(function_args),
  }
  if validate_record(candidate, expected_nonce=nonce) is None:
    raise RuntimeError("invalid Hermes MultiVerse dispatch-admission record")
  payload = (
      json.dumps(
          candidate, sort_keys=True, separators=(",", ":"), ensure_ascii=True
      ).encode("ascii")
      + b"\n"
  )
  if len(payload) > MAX_RECORD_BYTES:
    raise RuntimeError(
        "Hermes MultiVerse dispatch-admission record is oversized"
    )

  flags = os.O_WRONLY | os.O_APPEND
  if hasattr(os, "O_CLOEXEC"):
    flags |= os.O_CLOEXEC
  if hasattr(os, "O_NOFOLLOW"):
    flags |= os.O_NOFOLLOW
  fd = os.open(path, flags)
  try:
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o600
    ):
      raise RuntimeError("unsafe Hermes MultiVerse dispatch-admission file")
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
      view = memoryview(payload)
      while view:
        written = os.write(fd, view)
        if written <= 0:
          raise RuntimeError("short Hermes MultiVerse dispatch-admission write")
        view = view[written:]
      os.fsync(fd)
    finally:
      fcntl.flock(fd, fcntl.LOCK_UN)
  finally:
    os.close(fd)


__all__ = [
    "MAX_RECORD_BYTES",
    "NONCE_ENV",
    "PATH_ENV",
    "TOOL_PREFIX",
    "canonical_args_sha256",
    "validate_record",
    "write_dispatch_admission",
]
