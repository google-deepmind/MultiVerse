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

"""Strict, non-secret attestation produced by the secured vLLM smoke test."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
from typing import Any
from typing import Literal

from pydantic import BaseModel
from pydantic import ConfigDict
from pydantic import field_validator

from multiverse.vllm_deployment.config import validate_profile_id

MAX_DEPLOYMENT_REPORT_BYTES = 16 * 1024

_PROFILE_HASH_RE = re.compile(r"[0-9a-f]{64}\Z")
_MODEL_REVISION_RE = re.compile(r"[0-9a-f]{40}\Z")
_IMAGE_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}\Z")
_SERVED_MODEL_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,127}\Z")
_DEPLOYMENT_ID_RE = re.compile(r"[0-9a-f]{32}\Z")


class DeploymentReportError(ValueError):
  """Raised when a deployment report is not safe or structurally trusted."""


class DeploymentReport(BaseModel):
  """Minimal, immutable identity attested by a successful smoke test.

  This record intentionally contains no endpoint, path, token, log, command,
  timing, or free-form diagnostic field. The benchmark obtains its endpoint
  and inference credential independently from its frozen credential snapshot.
  """

  model_config = ConfigDict(
      extra="forbid", frozen=True, strict=True, validate_default=True
  )

  schema_version: Literal[1]
  policy_version: Literal["1"]
  deployment_id: str
  profile_id: str
  profile_hash: str
  served_model_name: str
  model_revision: str
  image_digest: str
  status: Literal["passed"]

  @field_validator("deployment_id")
  @classmethod
  def _deployment_id_is_server_generated(cls, value: str) -> str:
    if not _DEPLOYMENT_ID_RE.fullmatch(value):
      raise ValueError("deployment_id must be a server-generated UUID hex")
    return value

  @field_validator("profile_id")
  @classmethod
  def _profile_id_is_safe(cls, value: str) -> str:
    return validate_profile_id(value)

  @field_validator("profile_hash")
  @classmethod
  def _profile_hash_is_sha256(cls, value: str) -> str:
    if not _PROFILE_HASH_RE.fullmatch(value):
      raise ValueError("profile_hash must be a lowercase SHA-256 digest")
    return value

  @field_validator("served_model_name")
  @classmethod
  def _served_model_name_is_safe(cls, value: str) -> str:
    if not _SERVED_MODEL_RE.fullmatch(value) or ".." in value:
      raise ValueError("served_model_name contains unsafe characters")
    return value

  @field_validator("model_revision")
  @classmethod
  def _model_revision_is_full_commit(cls, value: str) -> str:
    if not _MODEL_REVISION_RE.fullmatch(value):
      raise ValueError(
          "model_revision must be a full lowercase 40-character commit"
      )
    return value

  @field_validator("image_digest")
  @classmethod
  def _image_digest_is_sha256(cls, value: str) -> str:
    if not _IMAGE_DIGEST_RE.fullmatch(value):
      raise ValueError("image_digest must be an exact sha256 image digest")
    return value

  def provenance(self) -> dict[str, str | int]:
    """Return stable provenance without the ephemeral live binding."""
    return self.model_dump(mode="json", exclude={"deployment_id"})


def _reject_duplicate_json_pairs(
    pairs: list[tuple[str, Any]],
) -> dict[str, Any]:
  result: dict[str, Any] = {}
  for key, value in pairs:
    if key in result:
      raise DeploymentReportError("deployment report has duplicate fields")
    result[key] = value
  return result


def _normalized_absolute_path(path: str | os.PathLike[str]) -> Path:
  raw = os.fspath(path)
  if (
      not raw
      or "\x00" in raw
      or any(ord(character) < 32 for character in raw)
      or raw.startswith("~")
  ):
    raise DeploymentReportError("deployment report path is invalid")
  candidate = Path(raw)
  if (
      not candidate.is_absolute()
      or candidate == Path("/")
      or os.path.normpath(raw) != raw
      or any(part in {".", ".."} for part in candidate.parts)
  ):
    raise DeploymentReportError(
        "deployment report path must be normalized and absolute"
    )
  return candidate


def _open_without_symlinks(path: Path) -> int:
  """Open ``path`` relative to trusted directory descriptors.

  Checking each component with ``O_NOFOLLOW`` avoids a final-component-only
  symlink check and keeps the opened file stable even if a writable parent is
  renamed immediately afterward.
  """
  read_flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
  no_follow = getattr(os, "O_NOFOLLOW", 0)
  non_blocking = getattr(os, "O_NONBLOCK", 0)
  directory = getattr(os, "O_DIRECTORY", 0)
  parent_fd = os.open("/", read_flags | directory)
  try:
    for component in path.parts[1:-1]:
      next_fd = os.open(
          component,
          read_flags | directory | no_follow,
          dir_fd=parent_fd,
      )
      os.close(parent_fd)
      parent_fd = next_fd
    # A FIFO must not hang the run before the regular-file fstat check below.
    return os.open(
        path.name,
        read_flags | no_follow | non_blocking,
        dir_fd=parent_fd,
    )
  except OSError as error:
    raise DeploymentReportError("deployment report is unavailable") from error
  finally:
    os.close(parent_fd)


def _read_bounded_report(path: Path) -> bytes:
  descriptor = _open_without_symlinks(path)
  try:
    metadata = os.fstat(descriptor)
    mode = stat.S_IMODE(metadata.st_mode)
    if not stat.S_ISREG(metadata.st_mode):
      raise DeploymentReportError("deployment report must be a regular file")
    if metadata.st_uid != os.geteuid():
      raise DeploymentReportError(
          "deployment report must be owned by the benchmark user"
      )
    if not mode & stat.S_IRUSR or mode & 0o077:
      raise DeploymentReportError(
          "deployment report must be owner-readable and owner-only"
      )
    if metadata.st_size > MAX_DEPLOYMENT_REPORT_BYTES:
      raise DeploymentReportError("deployment report is unexpectedly large")
    chunks: list[bytes] = []
    remaining = MAX_DEPLOYMENT_REPORT_BYTES + 1
    while remaining:
      chunk = os.read(descriptor, min(remaining, 4096))
      if not chunk:
        break
      chunks.append(chunk)
      remaining -= len(chunk)
    payload = b"".join(chunks)
    if len(payload) > MAX_DEPLOYMENT_REPORT_BYTES:
      raise DeploymentReportError("deployment report is unexpectedly large")
    return payload
  finally:
    os.close(descriptor)


def load_deployment_report(
    path: str | os.PathLike[str],
) -> DeploymentReport:
  """Load an owner-only report with duplicate-key and strict-schema checks."""
  path = _normalized_absolute_path(path)
  payload = _read_bounded_report(path)
  try:
    decoded = payload.decode("utf-8")
    raw = json.loads(decoded, object_pairs_hook=_reject_duplicate_json_pairs)
    if type(raw) is not dict:
      raise DeploymentReportError("deployment report must be a JSON object")
    return DeploymentReport.model_validate(raw)
  except DeploymentReportError:
    raise
  except (UnicodeDecodeError, json.JSONDecodeError):
    raise DeploymentReportError("deployment report is invalid JSON") from None
  except Exception:
    # Pydantic diagnostics include rejected input values. Keep them out of
    # runner output even though the approved schema itself is non-secret.
    raise DeploymentReportError(
        "deployment report does not match the approved schema"
    ) from None
