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

"""Import an immutable Hugging Face validation release into a fresh viewer store.

Only task data is imported. This command never executes initialization or gold
trajectories. Dataset credentials are used for download and are never recorded.
"""

import argparse
from datetime import datetime
from datetime import timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
from urllib.parse import quote

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from huggingface_hub import HfApi  # noqa: E402
from huggingface_hub import snapshot_download
import pyarrow.parquet as pq  # noqa: E402

from multiverse.benchmark.tasks import canonical_dumps  # noqa: E402
from multiverse.benchmark.tasks import dataset_files
from multiverse.benchmark.tasks import parse_hub_reference
from multiverse.schema.task_schema import task_from_row  # noqa: E402

SETTINGS = ("ST", "IF", "MT", "MTIF")
SHARD = re.compile(r"validation-\d{5}-of-\d{5}\.parquet\Z")


def parse_inputs(references):
  """Use evaluator Hub references to select validation directories or shards."""
  repository = revision = None
  paths = []
  for reference in references:
    repo, rev, path = parse_hub_reference(reference)
    if repository is not None and (repo, rev) != (repository, revision):
      raise ValueError("All inputs must use the same repository and revision")
    repository, revision = repo, rev
    parts = path.split("/")
    if (
        len(parts) not in (2, 3)
        or parts[0] != "data"
        or parts[1] not in SETTINGS
        or (len(parts) == 3 and not SHARD.fullmatch(parts[2]))
    ):
      raise ValueError(
          "Input must name data/<SETTING> or one validation Parquet shard"
          " under it (ST, IF, MT, MTIF)"
      )
    if any(
        path == previous
        or path.startswith(previous + "/")
        or previous.startswith(path + "/")
        for previous in paths
    ):
      raise ValueError("Inputs must not overlap or repeat")
    paths.append(path)
  if not paths:
    raise ValueError("Provide at least one --input dataset reference")
  settings = [
      setting
      for setting in SETTINGS
      if any(path.split("/")[1] == setting for path in paths)
  ]
  return repository, revision, settings, paths


def sha256_file(path: Path) -> str:
  digest = hashlib.sha256()
  with path.open("rb") as stream:
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
      digest.update(chunk)
  return digest.hexdigest()


def resolve_source(
    repository, revision, settings, *, token=None, snapshot_dir=None, paths=None
):
  """Resolve the branch once, then verify files against that immutable commit."""
  info = HfApi(token=token).dataset_info(
      repository, revision=revision, files_metadata=True
  )
  commit = info.sha
  if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
    raise ValueError("Hub did not return an immutable commit SHA")
  files = []
  for setting in settings:
    prefix = f"data/{setting}/"
    requested = {
        path
        for path in paths or [prefix.rstrip("/")]
        if path == prefix.rstrip("/") or path.startswith(prefix)
    }
    selected = sorted(
        (
            f
            for f in info.siblings
            if f.rfilename.startswith(prefix)
            and SHARD.fullmatch(f.rfilename.removeprefix(prefix))
            and (prefix.rstrip("/") in requested or f.rfilename in requested)
        ),
        key=lambda f: f.rfilename,
    )
    if not selected:
      raise ValueError(f"No validation files for {setting} at {commit}")
    missing = (
        requested
        - {prefix.rstrip("/")}
        - {entry.rfilename for entry in selected}
    )
    if missing:
      raise ValueError(f"Input files not found at {commit}: {sorted(missing)}")
    for entry in selected:
      lfs = entry.lfs
      checksum = getattr(lfs, "sha256", None)
      if checksum is None and isinstance(lfs, dict):
        checksum = lfs.get("sha256")
      if not checksum:
        raise ValueError(f"Missing Hub SHA256 for {entry.rfilename}")
      files.append({
          "path": entry.rfilename,
          "setting": setting,
          "sha256": checksum,
          "size": entry.size,
      })
  root = (
      Path(snapshot_dir)
      if snapshot_dir
      else Path(
          snapshot_download(
              repo_id=repository,
              repo_type="dataset",
              revision=commit,
              token=token,
              allow_patterns=[entry["path"] for entry in files],
          )
      )
  )
  for entry in files:
    path = root / entry["path"]
    if (
        sha256_file(path) != entry["sha256"]
        or path.stat().st_size != entry["size"]
    ):
      raise ValueError(
          f"Snapshot differs from pinned Hub file: {entry['path']}"
      )
  return root, commit, files


def import_snapshot(
    root,
    data_dir,
    *,
    repository,
    revision,
    resolved_revision,
    settings,
    files,
    paths=None,
):
  """Stage one task at a time, preserving task JSON and deterministic row order."""
  from visualizer.backend import samples

  root, data_dir = Path(root), Path(data_dir)
  if not re.fullmatch(r"[0-9a-f]{40}", resolved_revision):
    raise ValueError("resolved_revision must be a full commit SHA")
  if (
      not settings
      or len(set(settings)) != len(settings)
      or set(settings) - set(SETTINGS)
  ):
    raise ValueError("Choose distinct settings from ST, IF, MT, MTIF")
  settings = [setting for setting in SETTINGS if setting in settings]
  destination = data_dir / "samples"
  manifest_path = data_dir / "dataset-manifest.json"
  if manifest_path.exists() or (
      destination.exists() and any(destination.iterdir())
  ):
    raise ValueError(
        "Use a fresh data directory; existing samples are never replaced"
    )
  source_url = (
      f"https://huggingface.co/datasets/{repository}/tree/{resolved_revision}"
  )
  manifest = {
      "repository": repository,
      "revision": revision,
      "resolved_revision": resolved_revision,
      "source_url": source_url,
      "split": "validation",
      "settings": settings,
      "imported_at": datetime.now(timezone.utc).isoformat(),
      "counts": {},
      "total": 0,
      "files": [],
      "tasks": [],
  }
  data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
  staging = Path(tempfile.mkdtemp(prefix=".dataset-import-", dir=data_dir))
  previous_samples_dir = samples.settings.SAMPLES_DIR
  samples.settings.SAMPLES_DIR = staging
  seen = set()
  try:
    for setting in settings:
      selected = [entry for entry in files if entry["setting"] == setting]
      selected.sort(key=lambda entry: entry["path"])
      # Directories require a complete split, as in the evaluator. Explicit
      # file references select only those shards, even in a larger snapshot.
      prefix = f"data/{setting}"
      selected_paths = [
          path
          for path in paths or [prefix]
          if path == prefix or path.startswith(prefix + "/")
      ]
      setting_files = sorted(
          file
          for path in selected_paths
          for file in dataset_files(str(root / path))
      )
      expected = [str(root / entry["path"]) for entry in selected]
      if setting_files != expected or not expected:
        raise ValueError(
            f"{setting} must match the selected validation files; directory"
            " inputs require one complete validation split"
        )
      count = 0
      for entry in selected:
        relative = Path(entry["path"])
        if (
            relative.parent.as_posix() != f"data/{setting}"
            or not SHARD.fullmatch(relative.name)
        ):
          raise ValueError("Only validation shards may be imported")
        path = root / relative
        if (
            sha256_file(path) != entry["sha256"]
            or path.stat().st_size != entry["size"]
        ):
          raise ValueError(f"Parquet hash mismatch: {relative}")
        manifest["files"].append(dict(entry))
        row_index = 0
        for batch in pq.ParquetFile(path).iter_batches(batch_size=1):
          for row in batch.to_pylist():
            if row.get("setting", setting) != setting:
              raise ValueError(f"Row setting disagrees with {relative}")
            task = task_from_row(row)
            task_id = task["task_id"]
            if task_id in seen:
              raise ValueError(f"Duplicate task_id across dataset: {task_id}")
            samples.validate_sample(task)
            canonical = canonical_dumps(task)
            # The generic upload path converts gold trajectories from other formats.
            # A release import must refuse any conversion of source task data.
            if (
                canonical_dumps(samples.normalize_task(json.loads(canonical)))
                != canonical
            ):
              raise ValueError(f"Import would rewrite task {task_id}")
            result = samples.save_sample(canonical.encode())
            if result["id"] != task_id or samples.load(task_id) != task:
              raise ValueError(
                  f"Saved task identity/content mismatch: {task_id}"
              )
            task_digest = sha256_file(staging / f"{task_id}.json")
            record = {
                "task_id": task_id,
                "setting": setting,
                "split": "validation",
                "dataset_order": len(manifest["tasks"]),
                "source_file": entry["path"],
                "source_row": row_index,
                "task_sha256": task_digest,
                "canonical_task_sha256": (
                    hashlib.sha256(canonical.encode()).hexdigest()
                ),
            }
            metadata_path = staging / f"{task_id}.meta.json"
            metadata = json.loads(metadata_path.read_text())
            metadata.update(record)
            metadata.update({
                "repository": repository,
                "revision": revision,
                "resolved_revision": resolved_revision,
                "source_url": (
                    f"https://huggingface.co/datasets/{repository}/blob/"
                    f"{resolved_revision}/{quote(entry['path'], safe='/')}"
                ),
                "sha256": entry["sha256"],
            })
            samples._write_private(
                metadata_path, json.dumps(metadata, indent=2).encode()
            )
            manifest["tasks"].append(record)
            seen.add(task_id)
            row_index += 1
            count += 1
      manifest["counts"][setting] = count
    manifest["total"] = len(manifest["tasks"])
    if not manifest["total"]:
      raise ValueError("The validation dataset is empty")
    temporary_manifest = staging / "dataset-manifest.json"
    samples._write_private(
        temporary_manifest, json.dumps(manifest, indent=2).encode()
    )
    if destination.exists():
      destination.rmdir()
    staging.rename(destination)
    (destination / "dataset-manifest.json").replace(manifest_path)
    return manifest
  finally:
    samples.settings.SAMPLES_DIR = previous_samples_dir
    if staging.exists():
      shutil.rmtree(staging)


def hub_error_message(repository, revision, error):
  """One line that names why the Hub did not give the dataset."""
  cause = type(error).__name__
  status = getattr(getattr(error, "response", None), "status_code", None)
  if status:
    cause += f", HTTP {status}"
  reason = (getattr(error, "server_message", None) or "").strip()
  if reason:
    cause += f": {reason}"
  return (
      f"Cannot read hf://datasets/{repository}@{revision} ({cause}). Check the"
      " repository and revision; a private or gated dataset needs an access"
      " token in HF_TOKEN."
  )


def _failed(message):
  print(message, file=sys.stderr)
  return 1


def main(argv=None):
  parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
  parser.add_argument(
      "--input",
      nargs="+",
      action="extend",
      required=True,
      help=(
          "Validation dataset references, as in the evaluator:"
          " hf://datasets/<repository>[@<revision>]/data/<SETTING> or an"
          " individual validation Parquet shard. Multiple inputs must share"
          " one repository and revision."
      ),
  )
  parser.add_argument(
      "--data_dir",
      type=Path,
      default=Path(
          os.environ.get("VIZ_DATA_DIR", str(REPO_ROOT / "visualizer" / "data"))
      ),
  )
  parser.add_argument(
      "--snapshot_dir",
      type=Path,
      help=(
          "Reuse local Parquet files after checking every hash against the"
          " pinned Hub commit"
      ),
  )
  parser.add_argument(
      "--token_env",
      default="HF_TOKEN",
      help=(
          "Environment variable containing a Hub read token; its value is never"
          " saved"
      ),
  )
  args = parser.parse_args(argv)
  try:
    repository, revision, settings, paths = parse_inputs(args.input)
  except ValueError as error:
    parser.error(str(error))
  os.environ["VIZ_DATA_DIR"] = str(args.data_dir.resolve())
  try:
    root, commit, files = resolve_source(
        repository,
        revision,
        settings,
        token=os.environ.get(args.token_env),
        snapshot_dir=args.snapshot_dir,
        paths=paths,
    )
  except ValueError as error:
    return _failed(f"Import failed: {error}")
  except Exception as error:  # noqa: BLE001 - reported as one Hub error
    return _failed(hub_error_message(repository, revision, error))
  try:
    manifest = import_snapshot(
        root,
        args.data_dir,
        repository=repository,
        revision=revision,
        resolved_revision=commit,
        settings=settings,
        files=files,
        paths=paths,
    )
  except ValueError as error:
    return _failed(f"Import failed: {error}")
  print(
      json.dumps(
          {
              key: manifest[key]
              for key in (
                  "repository",
                  "revision",
                  "resolved_revision",
                  "split",
                  "counts",
                  "total",
              )
          },
          indent=2,
      )
  )
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
