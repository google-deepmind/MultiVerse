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

"""Host-owned inference and scoring identity embedded in result records."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from typing import Any

from multiverse.results.persistence import atomic_write_json

INFERENCE_IDENTITY_FIELD = "multiverse_inference_identity"
INFERENCE_IDENTITY_SCHEMA_VERSION = 2
SCORING_IDENTITY_FIELD = "multiverse_scoring_identity"
SCORING_IDENTITY_SCHEMA_VERSION = 2

# These reference fields do not participate in task execution.
# Everything else is retained by default, including unknown future fields.
# In particular, verification stays in the inference
# digest: its assertion code executes inside the live task environment and a
# later host-only rescore cannot reconstruct that environment safely.
_SCORING_ONLY_TOP_LEVEL_FIELDS = frozenset({
    "gold_trajectories",
})


def _read_regular_json_object(path: str | os.PathLike[str]) -> dict[str, Any]:
  flags = os.O_RDONLY
  if hasattr(os, "O_NOFOLLOW"):
    flags |= os.O_NOFOLLOW
  descriptor = os.open(os.fspath(path), flags)
  try:
    file_stat = os.fstat(descriptor)
    if not stat.S_ISREG(file_stat.st_mode):
      raise RuntimeError("result identity source is not a regular file")
    with os.fdopen(descriptor, "r", encoding="utf-8") as result_file:
      descriptor = -1
      payload = json.load(result_file)
  finally:
    if descriptor >= 0:
      os.close(descriptor)
  if not isinstance(payload, dict):
    raise RuntimeError("result identity source is not a JSON object")
  return payload


def get_inference_identity(payload: dict[str, Any]) -> Any:
  """Return the inference identity embedded in a result object, if any."""
  return payload.get(INFERENCE_IDENTITY_FIELD)


def get_scoring_identity(payload: dict[str, Any]) -> Any:
  """Return the scoring identity embedded in a result object, if any."""
  return payload.get(SCORING_IDENTITY_FIELD)


def read_inference_identity(
    path: str | os.PathLike[str],
) -> dict[str, Any] | None:
  """Read the embedded identity from one regular result object."""
  payload = _read_regular_json_object(path)
  identity = get_inference_identity(payload)
  return identity if isinstance(identity, dict) else None


def read_scoring_identity(
    path: str | os.PathLike[str],
) -> dict[str, Any] | None:
  """Read the host-owned scoring identity from one result object."""
  payload = _read_regular_json_object(path)
  identity = get_scoring_identity(payload)
  return identity if isinstance(identity, dict) else None


def sample_input_digests(
    path: str | os.PathLike[str],
) -> tuple[str, str]:
  """Return stable per-sample inference and scoring input digests."""
  sample = _read_regular_json_object(path)
  return sample_input_digests_from_object(sample)


def sample_input_digests_from_object(
    sample: dict[str, Any],
) -> tuple[str, str]:
  """Hash one already-snapshotted sample without reopening its path."""
  if not isinstance(sample, dict):
    raise TypeError("sample input digest requires a JSON object")
  inference_projection = {
      key: value
      for key, value in sample.items()
      if key not in _SCORING_ONLY_TOP_LEVEL_FIELDS
  }

  def digest(value: object) -> str:
    canonical = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()

  return digest(inference_projection), digest(sample)


def stamp_inference_identity(
    path: str | os.PathLike[str], identity: dict[str, Any]
) -> None:
  """Atomically replace any container-authored identity with the host value."""
  if identity.get("schema_version") != INFERENCE_IDENTITY_SCHEMA_VERSION:
    raise ValueError("unsupported inference identity schema")
  payload = _read_regular_json_object(path)
  payload[INFERENCE_IDENTITY_FIELD] = identity
  atomic_write_json(os.fspath(path), payload)


def stamp_scoring_identity(
    path: str | os.PathLike[str],
    identity: dict[str, Any],
    *,
    reused_score_sha256: str | None = None,
) -> None:
  """Bind a host score and, for a one-vote projection, its full source."""
  if identity.get("schema_version") != SCORING_IDENTITY_SCHEMA_VERSION:
    raise ValueError("unsupported scoring identity schema")
  payload = _read_regular_json_object(path)
  payload[SCORING_IDENTITY_FIELD] = identity
  if (
      reused_score_sha256 is not None
      and identity["scoring_semantics"]["number_of_verifier_votes"] == 1
  ):
    payload["verifier_vote_source_sha256"] = reused_score_sha256
  else:
    payload.pop("verifier_vote_source_sha256", None)
  atomic_write_json(os.fspath(path), payload)


__all__ = [
    "get_inference_identity",
    "get_scoring_identity",
    "INFERENCE_IDENTITY_FIELD",
    "INFERENCE_IDENTITY_SCHEMA_VERSION",
    "read_scoring_identity",
    "read_inference_identity",
    "sample_input_digests",
    "sample_input_digests_from_object",
    "SCORING_IDENTITY_FIELD",
    "SCORING_IDENTITY_SCHEMA_VERSION",
    "stamp_scoring_identity",
    "stamp_inference_identity",
]
