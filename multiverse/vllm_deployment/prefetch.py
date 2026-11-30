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

"""Administrative preparation of exact, immutable Hugging Face snapshots."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import stat
from typing import Any
from typing import Callable

from pydantic import BaseModel
from pydantic import ConfigDict
from pydantic import field_validator

from multiverse.vllm_deployment.config import load_profile_registry
from multiverse.vllm_deployment.config import load_server_config
from multiverse.vllm_deployment.config import ProfileRegistry
from multiverse.vllm_deployment.config import read_token_file
from multiverse.vllm_deployment.config import require_pinned_revision
from multiverse.vllm_deployment.config import ServerConfig
from multiverse.vllm_deployment.config import utc_now_iso
from multiverse.vllm_deployment.config import validate_profile_id
from multiverse.vllm_deployment.config import VllmConfigurationError

MANIFEST_NAME = ".multiverse-vllm-snapshot.json"
STAGING_DIRECTORY = ".staging"

SnapshotDownloader = Callable[..., str | Path]


class PrefetchError(RuntimeError):
  """Raised when an immutable snapshot cannot be safely prepared."""


class SnapshotManifest(BaseModel):
  """Non-secret identity written into every completed snapshot."""

  model_config = ConfigDict(
      extra="forbid", frozen=True, strict=True, validate_default=True
  )

  schema_version: int
  profile_id: str
  profile_hash: str
  repository: str
  revision: str
  path: str
  completed_at: str

  @field_validator("schema_version")
  @classmethod
  def _schema_version_is_known(cls, value: int) -> int:
    if value != 1:
      raise ValueError("unsupported snapshot manifest schema")
    return value

  @field_validator("profile_id")
  @classmethod
  def _profile_id_is_safe(cls, value: str) -> str:
    return validate_profile_id(value)

  @field_validator("profile_hash")
  @classmethod
  def _profile_hash_is_sha256(cls, value: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{64}", value):
      raise ValueError("profile_hash must be a lowercase SHA-256 digest")
    return value

  @field_validator("revision")
  @classmethod
  def _revision_is_full_commit(cls, value: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{40}", value):
      raise ValueError("revision must be a full lowercase commit")
    return value

  @field_validator("path")
  @classmethod
  def _path_is_absolute(cls, value: str) -> str:
    if not Path(value).is_absolute() or "\x00" in value:
      raise ValueError("snapshot path must be absolute")
    return value

  @field_validator("completed_at")
  @classmethod
  def _timestamp_is_canonical_utc(cls, value: str) -> str:
    if not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z", value
    ):
      raise ValueError("completed_at must be an ISO-8601 UTC timestamp")
    return value


def _default_downloader(**kwargs: Any) -> str | Path:
  # Keep the administrative dependency and all network work out of imports.
  from huggingface_hub import snapshot_download

  return snapshot_download(**kwargs)


def _require_secure_directory(path: Path, *, label: str) -> Path:
  """Require an existing, owned directory with no symlink path components."""
  try:
    resolved = path.resolve(strict=True)
    metadata = path.stat(follow_symlinks=False)
  except OSError as exc:
    raise PrefetchError(f"{label} is unavailable") from exc
  if resolved != path:
    raise PrefetchError(f"{label} must not contain symlinks")
  if not stat.S_ISDIR(metadata.st_mode):
    raise PrefetchError(f"{label} must be a directory")
  if metadata.st_uid != os.geteuid():
    raise PrefetchError(f"{label} must be owned by the current service user")
  if stat.S_IMODE(metadata.st_mode) & 0o022:
    raise PrefetchError(f"{label} must not be group- or world-writable")
  return resolved


def _mkdir_owned(path: Path) -> None:
  try:
    path.mkdir(mode=0o700, exist_ok=False)
  except FileExistsError:
    _require_secure_directory(path, label="snapshot directory")
  except OSError as exc:
    raise PrefetchError("cannot create snapshot directory") from exc


def _assert_contained(path: Path, root: Path, *, strict: bool) -> Path:
  try:
    resolved = path.resolve(strict=strict)
  except OSError as exc:
    raise PrefetchError("snapshot path cannot be resolved") from exc
  if resolved != root and not resolved.is_relative_to(root):
    raise PrefetchError("snapshot path escaped the configured model root")
  return resolved


def _validate_snapshot_tree(snapshot: Path, model_root: Path) -> None:
  """Reject symlinks, special files, escapes, and empty downloads."""
  _assert_contained(snapshot, model_root, strict=True)
  regular_files = 0
  for current, directories, files in os.walk(snapshot, followlinks=False):
    current_path = Path(current)
    _assert_contained(current_path, model_root, strict=True)
    for name in [*directories, *files]:
      candidate = current_path / name
      try:
        metadata = candidate.lstat()
      except OSError as exc:
        raise PrefetchError(
            "downloaded snapshot changed during validation"
        ) from exc
      if stat.S_ISLNK(metadata.st_mode):
        raise PrefetchError("downloaded snapshots must not contain symlinks")
      _assert_contained(candidate, model_root, strict=True)
      if name in directories:
        if not stat.S_ISDIR(metadata.st_mode):
          raise PrefetchError("snapshot directory entry is not a directory")
      elif stat.S_ISREG(metadata.st_mode):
        if candidate.name != MANIFEST_NAME:
          regular_files += 1
      else:
        raise PrefetchError(
            "downloaded snapshots must contain regular files only"
        )
  if regular_files == 0:
    raise PrefetchError("downloaded snapshot is empty")


def _pinned_revision(profile_id: str, registry: ProfileRegistry) -> str:
  """Return the commit of the one immutable snapshot of a profile.

  Prefetch publishes a snapshot under `model_root/<profile_id>/<revision>`
  and refuses to replace it, so the revision must be a full commit. The model
  schema accepts a branch, a tag or no revision; this tool does not.
  """
  try:
    profile = registry.profiles[profile_id]
  except KeyError as exc:
    raise PrefetchError(f"unknown profile: {profile_id}") from exc
  try:
    return require_pinned_revision(profile_id, profile)
  except VllmConfigurationError as exc:
    raise PrefetchError(str(exc)) from exc


def _expected_manifest(
    profile_id: str,
    registry: ProfileRegistry,
    destination: Path,
    *,
    completed_at: str,
) -> SnapshotManifest:
  profile = registry.profiles[profile_id]
  return SnapshotManifest(
      schema_version=1,
      profile_id=profile_id,
      profile_hash=registry.profile_hash(profile_id),
      repository=profile.repository,
      revision=_pinned_revision(profile_id, registry),
      path=os.fspath(destination),
      completed_at=completed_at,
  )


def _load_manifest(path: Path) -> SnapshotManifest:
  def reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
      if key in result:
        raise PrefetchError("snapshot manifest contains duplicate fields")
      result[key] = value
    return result

  try:
    metadata = path.lstat()
    if not stat.S_ISREG(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
      raise PrefetchError("snapshot manifest must be a regular file")
    if metadata.st_size > 64 * 1024:
      raise PrefetchError("snapshot manifest is unexpectedly large")
    payload = json.loads(
        path.read_text(encoding="utf-8"), object_pairs_hook=reject_duplicates
    )
    if type(payload) is not dict:
      raise PrefetchError("snapshot manifest must be a JSON object")
    return SnapshotManifest.model_validate(payload)
  except PrefetchError:
    raise
  except Exception as exc:
    raise PrefetchError("snapshot manifest is invalid") from exc


def _validate_existing_snapshot(
    destination: Path,
    profile_id: str,
    registry: ProfileRegistry,
    model_root: Path,
) -> SnapshotManifest:
  if destination.is_symlink() or not destination.is_dir():
    raise PrefetchError("existing snapshot target is not a trusted directory")
  _validate_snapshot_tree(destination, model_root)
  manifest = _load_manifest(destination / MANIFEST_NAME)
  expected = _expected_manifest(
      profile_id,
      registry,
      destination,
      completed_at=manifest.completed_at,
  )
  if manifest != expected:
    raise PrefetchError("existing snapshot manifest does not match the profile")
  return manifest


def _write_manifest(path: Path, manifest: SnapshotManifest) -> None:
  payload = (
      json.dumps(
          manifest.model_dump(mode="json"),
          ensure_ascii=True,
          indent=2,
          sort_keys=True,
      )
      + "\n"
  ).encode("ascii")
  flags = (
      os.O_WRONLY
      | os.O_CREAT
      | os.O_EXCL
      | getattr(os, "O_CLOEXEC", 0)
      | getattr(os, "O_NOFOLLOW", 0)
  )
  try:
    fd = os.open(path, flags, 0o600)
    try:
      os.write(fd, payload)
      os.fsync(fd)
    finally:
      os.close(fd)
  except OSError as exc:
    raise PrefetchError("cannot write snapshot manifest") from exc


def snapshot_destination(
    profile_id: str, registry: ProfileRegistry, config: ServerConfig
) -> Path:
  """Return the deterministic publication path for one exact revision."""
  validate_profile_id(profile_id)
  return config.model_root / profile_id / _pinned_revision(profile_id, registry)


def prefetch_profile(
    profile_id: str,
    registry: ProfileRegistry,
    config: ServerConfig,
    *,
    downloader: SnapshotDownloader = _default_downloader,
) -> SnapshotManifest:
  """Download and atomically publish one exact configured model snapshot.

  An already complete, exactly matching snapshot is returned idempotently.
  Any partial or mismatched target is refused rather than adopted or replaced.
  """
  validate_profile_id(profile_id)
  if profile_id not in registry.profiles:
    raise PrefetchError(
        f"unknown or unconfigured profile: {profile_id}. Prefetch downloads"
        " the model of a managed profile, and no model file has that"
        " deployment.profile_id; a deployment section without profile_id is"
        " a self-hosted recipe, which prefetch does not manage"
    )
  if profile_id not in config.profiles:
    raise PrefetchError(
        f"unknown or unconfigured profile: {profile_id}. The server"
        " configuration does not enable it under profiles"
    )
  # Checked before any directory is created: prefetch needs a full commit.
  revision = _pinned_revision(profile_id, registry)

  model_root = _require_secure_directory(
      config.model_root, label="configured model root"
  )
  destination = snapshot_destination(profile_id, registry, config)
  _assert_contained(destination, model_root, strict=False)
  profile_directory = model_root / profile_id
  staging_root = model_root / STAGING_DIRECTORY
  _mkdir_owned(profile_directory)
  _mkdir_owned(staging_root)

  if destination.exists() or destination.is_symlink():
    return _validate_existing_snapshot(
        destination, profile_id, registry, model_root
    )

  profile = registry.profiles[profile_id]
  stage = staging_root / f"{profile_id}-{revision}.partial"
  _assert_contained(stage, model_root, strict=False)
  try:
    stage.mkdir(mode=0o700, exist_ok=False)
  except FileExistsError as exc:
    raise PrefetchError(
        "a partial snapshot already exists; inspect or remove it explicitly"
    ) from exc
  except OSError as exc:
    raise PrefetchError("cannot create snapshot staging directory") from exc

  published = False
  try:
    token: str | bool = False
    if config.hf_token_file is not None:
      # Hugging Face access tokens are provider-issued rather than locally
      # generated bearer credentials, so only non-empty protected material is
      # required here.  The token is passed solely to the download call.
      token = read_token_file(
          config.hf_token_file, minimum_characters=1
      ).get_secret_value()
    try:
      downloaded = Path(
          downloader(
              repo_id=profile.repository,
              revision=revision,
              local_dir=stage,
              token=token,
          )
      )
    except Exception:
      raise PrefetchError("snapshot download failed") from None
    finally:
      token = False

    if downloaded.resolve(strict=True) != stage.resolve(strict=True):
      raise PrefetchError("downloader returned a path outside its staging root")
    _validate_snapshot_tree(stage, model_root)

    manifest = _expected_manifest(
        profile_id,
        registry,
        destination,
        completed_at=utc_now_iso(),
    )
    _write_manifest(stage / MANIFEST_NAME, manifest)
    _validate_snapshot_tree(stage, model_root)

    if destination.exists() or destination.is_symlink():
      raise PrefetchError("snapshot target appeared during download")
    try:
      os.rename(stage, destination)
      published = True
      directory_fd = os.open(profile_directory, os.O_RDONLY | os.O_DIRECTORY)
      try:
        os.fsync(directory_fd)
      finally:
        os.close(directory_fd)
    except OSError as exc:
      raise PrefetchError("cannot atomically publish snapshot") from exc

    return _validate_existing_snapshot(
        destination, profile_id, registry, model_root
    )
  finally:
    if not published and stage.exists() and not stage.is_symlink():
      shutil.rmtree(stage)


def _build_parser() -> argparse.ArgumentParser:
  parser = argparse.ArgumentParser(
      description="Prefetch an exact MultiVerse vLLM model snapshot"
  )
  parser.add_argument("--profile_id", required=True)
  parser.add_argument(
      "--profiles",
      type=Path,
      default=None,
      help="directory of unified model JSON documents",
  )
  parser.add_argument(
      "--server_config", type=Path, required=True, help="GPU-host config JSON"
  )
  return parser


def main(argv: list[str] | None = None) -> int:
  args = _build_parser().parse_args(argv)
  registry = (
      load_profile_registry(args.profiles)
      if args.profiles is not None
      else load_profile_registry()
  )
  config = load_server_config(args.server_config, registry)
  manifest = prefetch_profile(args.profile_id, registry, config)
  print(
      json.dumps(
          manifest.model_dump(mode="json"),
          ensure_ascii=True,
          sort_keys=True,
      )
  )
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
