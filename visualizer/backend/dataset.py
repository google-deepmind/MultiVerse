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

"""Provenance for a locally imported, pinned dataset snapshot."""

import hashlib
import json

from . import samples
from . import settings


def manifest() -> dict | None:
  path = settings.VIZ_DATA_DIR / "dataset-manifest.json"
  return json.loads(path.read_text()) if path.is_file() else None


def public_manifest() -> dict | None:
  data = manifest()
  if data is None:
    return None
  return {
      "repo_id": data["repository"],
      "revision": data["revision"],
      "resolved_revision": data["resolved_revision"],
      "split": data["split"],
      "task_count": data["total"],
      "source_url": data["source_url"],
      "counts": data["counts"],
  }


def verified_sample_ids() -> frozenset[str]:
  data = manifest()
  if not data or not data.get("tasks"):
    raise RuntimeError(
        "Read-only dataset serving requires an imported manifest"
    )
  records = data["tasks"]
  ids = frozenset(record["task_id"] for record in records)
  if len(ids) != len(records) or len(ids) != data["total"]:
    raise RuntimeError("Dataset manifest has inconsistent task IDs/counts")
  for record in records:
    raw = samples.sample_path(record["task_id"]).read_bytes()
    if hashlib.sha256(raw).hexdigest() != record["task_sha256"]:
      raise RuntimeError(
          f"Imported task differs from its manifest: {record['task_id']}"
      )
  return ids
