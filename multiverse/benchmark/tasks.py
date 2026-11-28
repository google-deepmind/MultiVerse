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

"""Load a task dataset and write its tasks as canonical, per-sample JSON files.

Tasks are distributed as a Hugging Face dataset: Parquet files with one row
per task (see ``multiverse.schema.task_schema`` for the columns). This is the
host-side step that reads the tasks of one setting and materializes each of
them as a standalone ``<sample_id>.json`` file. The eval runner bind-mounts
one such file (read-only) into each container; see
``runner.start_harness_containers``.

Dataset references
------------------
A dataset reference names the tasks of one setting. It is one of:
  * a Parquet file;
  * a directory that holds the Parquet files of one setting and one split,
    such as ``data/ST`` of a downloaded copy of the dataset;
  * ``hf://datasets/<repository>[@<revision>]/<path>``: one of the two forms
    above inside a Hugging Face dataset repository, for example
    ``hf://datasets/google/MultiVerse@v1.1.0/data/ST``. The files are
    downloaded once into the Hugging Face cache. A private or gated
    repository needs an access token in ``HF_TOKEN``.

Content-addressed output
------------------------
Samples are written under
``<output_root>/<dataset_name>-<sha256>-schema-<schema_fingerprint>/`` where
``<sha256>`` is the digest of the dataset files and the schema fingerprint
covers the task columns and the JSON format version. Two consequences:
  * An altered dataset (different bytes -> different digest) lands in a *new*
    directory, so it never reuses another version's stale sample files.
  * Re-running over the same dataset and schema targets the same directory,
    and writes are idempotent + atomic, so concurrent runs share identical
    files instead of racing to wipe each other.

Canonical JSON
--------------
Keys are sorted at every level in the final dump, so the bytes of a sample
file are a pure function of the task and the schema.
"""

import argparse
import dataclasses
import functools
import hashlib
import json
import os
import re
from typing import Any
from typing import Dict
from typing import List
from typing import Optional
from urllib.parse import unquote

from multiverse.config import PROJECT_ROOT
from multiverse.config import SAMPLES_DIR
from multiverse.schema.task_schema import normalize_task
from multiverse.schema.task_schema import row_from_task
from multiverse.schema.task_schema import TASK_COLUMNS
from multiverse.schema.task_schema import task_from_row
from multiverse.schema.task_schema import TASK_LIST_COLUMNS
from multiverse.schema.task_schema import TASK_SCHEMA_FINGERPRINT
from multiverse.schema.task_schema import TASK_VALUE_COLUMNS

HUB_PREFIX = "hf://datasets/"
PARQUET_SUFFIX = ".parquet"
_HUB_REFERENCE_RE = re.compile(
    r"hf://datasets/(?P<repository>[^/@\s]+/[^/@\s]+)"
    r"(?:@(?P<revision>[^/\s]+))?/(?P<path>\S+)"
)
# Files of a split as the dataset names them: <split>-<index>-of-<count>.
_SHARD_RE = re.compile(
    r"(?P<split>.+)-(?P<index>\d{5})-of-(?P<count>\d{5})\.parquet"
)


class DatasetUnavailableError(ValueError):
  """A dataset reference could not be read or downloaded."""


def is_hub_reference(reference: object) -> bool:
  """True for a reference into a Hugging Face dataset repository."""
  return str(reference).startswith("hf://")


def normalize_reference(reference: object) -> str:
  """Make a local reference absolute; a Hub reference is left as it is."""
  reference = str(reference)
  if is_hub_reference(reference):
    return reference
  return os.path.abspath(reference)


def resolve_input_reference(
    input_path: Optional[str],
    project_root=PROJECT_ROOT,
) -> str:
  """Return an explicit dataset reference; no task set is bundled."""
  if not input_path:
    raise ValueError(
        "No bundled default dataset; provide an explicit dataset reference"
    )
  return str(input_path)


def parse_hub_reference(reference: str) -> tuple[str, str, str]:
  """Split a Hub reference into repository, revision and path."""
  match = _HUB_REFERENCE_RE.fullmatch(str(reference))
  if match is None:
    raise DatasetUnavailableError(
        f"Not a dataset reference: {reference!r}. Expected"
        " hf://datasets/<repository>[@<revision>]/<path>"
    )
  return (
      match["repository"],
      unquote(match["revision"] or "main"),
      match["path"].strip("/"),
  )


@functools.lru_cache(maxsize=None)
def _download(repository: str, revision: str, path: str) -> str:
  """Download the Parquet files under a repository path; return its local form."""
  try:
    from huggingface_hub import snapshot_download

    pattern = (
        path if path.endswith(PARQUET_SUFFIX) else f"{path}/*{PARQUET_SUFFIX}"
    )
    root = snapshot_download(
        repo_id=repository,
        repo_type="dataset",
        revision=revision,
        allow_patterns=[pattern],
    )
  except Exception as error:  # noqa: BLE001 - reported as one reference error
    raise DatasetUnavailableError(
        f"Cannot download {HUB_PREFIX}{repository}@{revision}/{path}:"
        f" {type(error).__name__}. Check the repository, revision and path;"
        " a private or gated dataset needs an access token in HF_TOKEN."
    ) from error
  return os.path.join(root, *path.split("/"))


def _local_path(reference: str) -> str:
  """The local file or directory that a reference names."""
  reference = str(reference)
  if is_hub_reference(reference):
    return _download(*parse_hub_reference(reference))
  return reference


def dataset_files(reference: str) -> List[str]:
  """The Parquet files of a dataset reference, in row order."""
  path = _local_path(reference)
  if os.path.isfile(path):
    return [path]
  if not os.path.isdir(path):
    raise FileNotFoundError(f"Dataset not found: {reference}")
  names = sorted(
      name for name in os.listdir(path) if name.endswith(PARQUET_SUFFIX)
  )
  if not names:
    raise DatasetUnavailableError(f"No Parquet files in {reference}")
  shards = [_SHARD_RE.fullmatch(name) for name in names]
  if all(shards):
    splits = sorted({shard["split"] for shard in shards})
    if len(splits) != 1:
      raise DatasetUnavailableError(
          f"{reference} holds the splits {', '.join(splits)}; name the files"
          " of one split"
      )
    expected = [
        f"{splits[0]}-{index:05d}-of-{len(names):05d}{PARQUET_SUFFIX}"
        for index in range(len(names))
    ]
    if names != expected:
      raise DatasetUnavailableError(
          f"{reference} does not hold the complete file set of its split"
      )
  return [os.path.join(path, name) for name in names]


def dataset_digest(reference: str) -> str:
  """sha256 hex of the dataset's file bytes, in row order (streamed)."""
  h = hashlib.sha256()
  for path in dataset_files(reference):
    with open(path, "rb") as f:
      for chunk in iter(lambda: f.read(1 << 20), b""):
        h.update(chunk)
  return h.hexdigest()


def dataset_name(reference: str) -> str:
  """A short name of the dataset for eval names and cache directories."""
  reference = str(reference)
  if is_hub_reference(reference):
    repository, revision, path = parse_hub_reference(reference)
    parts = [repository.split("/")[-1], revision, os.path.basename(path)]
  else:
    path = os.path.abspath(reference)
    parts = [os.path.basename(path)]
    parent = os.path.dirname(path)
    if os.path.basename(parent) == "data" and not path.endswith(PARQUET_SUFFIX):
      parts.insert(0, os.path.basename(os.path.dirname(parent)))
  if parts[-1].endswith(PARQUET_SUFFIX):
    parts[-1] = parts[-1][: -len(PARQUET_SUFFIX)]
  name = "-".join(part for part in parts if part)
  return re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-") or "dataset"


def dataset_dir(
    output_root, reference: str, digest: Optional[str] = None
) -> str:
  """Output directory keyed by dataset bytes and the canonical task JSON schema."""
  if digest is None:
    digest = dataset_digest(reference)
  return os.path.join(
      str(output_root),
      f"{dataset_name(reference)}-{digest}-schema-{TASK_SCHEMA_FINGERPRINT}",
  )


def _read_rows(path: str, columns: Optional[List[str]] = None):
  """Yield the rows of one Parquet file as dictionaries."""
  import pyarrow.parquet as pq

  try:
    parquet_file = pq.ParquetFile(path)
  except Exception as error:  # noqa: BLE001 - not a readable Parquet file
    raise DatasetUnavailableError(
        f"Cannot read {path} as a Parquet task file: {type(error).__name__}"
    ) from error
  if "task_id" not in parquet_file.schema_arrow.names:
    raise DatasetUnavailableError(f"{path} has no task_id column")
  for batch in parquet_file.iter_batches(batch_size=16, columns=columns):
    yield from batch.to_pylist()


def parse_samples(
    reference: str,
) -> List[Dict[str, Any]]:
  """Read a dataset into a list of task dicts (no ``sample_id`` yet)."""
  return [
      task_from_row(row)
      for path in dataset_files(reference)
      for row in _read_rows(path)
  ]


def dataset_task_ids(reference: str) -> List[str]:
  """The task IDs of a dataset in row order, read without the task bodies."""
  return [
      str(row["task_id"])
      for path in dataset_files(reference)
      for row in _read_rows(path, columns=["task_id"])
  ]


def write_tasks(path: str, tasks: List[Dict[str, Any]]) -> str:
  """Write tasks to one Parquet task file; return its path.

  The file holds the task columns only. It is meant for small task sets of
  your own, such as a smoke-test sample.
  """
  import pyarrow as pa
  import pyarrow.parquet as pq

  # A list field that is not nested data is a list of strings; every other
  # column is text.
  string_lists = set(TASK_LIST_COLUMNS) & set(TASK_VALUE_COLUMNS)
  schema = pa.schema([
      (name, pa.list_(pa.string()) if name in string_lists else pa.string())
      for name in TASK_COLUMNS
  ])
  table = pa.Table.from_pylist(
      [row_from_task(task) for task in tasks], schema=schema
  )
  pq.write_table(table, path, compression="zstd")
  return str(path)


def assign_sample_ids(samples: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
  """Stamp each sample's ``sample_id`` from its position in the FULL dataset.

  The id is ``NNNNN_<task_id>``. The global index keeps ids distinct even when
  two tasks share a ``task_id``. Indexing off the full (unfiltered) list
  keeps a sample's id, and thus its result filename, stable across filtered
  re-runs (e.g. ``--samples <id>``). The id is not stored in the dataset, so
  it only has meaning relative to the whole set.
  """
  for index, sample in enumerate(samples):
    canonical = normalize_task(sample)
    sample.clear()
    sample.update(canonical)
    sample["sample_id"] = f"{index:05d}_{sample.get('task_id', '')}"
  return samples


class SampleSelectionError(ValueError):
  """A ``--samples`` selector matched nothing, or only part of what it named.

  Carries the structured detail so both entry points can print the same
  diagnostic: ``missing`` are the requested ids that no sample has,
  ``matched`` are the ids that resolved.
  """

  def __init__(self, message: str, *, missing=None, matched=None):
    super().__init__(message)
    self.missing = list(missing or [])
    self.matched = list(matched or [])


# The name of a result file: the five-digit position of the task in its
# dataset, then its task ID (see `assign_sample_ids`).
_RESULT_NAME = re.compile(r"\d{5}_(.+)")


def _exact_selector_targets(sample_type: str, dataset_ids) -> List[str]:
  """Return de-duplicated exact task IDs in caller-specified order.

  The results name a task `<position>_<task_id>`. A name in that form is read
  as the task ID it ends with, unless the dataset has a task with the whole
  name as its ID.
  """
  target_ids: List[str] = []
  for raw in str(sample_type).split(","):
    candidate = raw.strip()
    result_name = _RESULT_NAME.fullmatch(candidate)
    if (
        result_name
        and candidate not in dataset_ids
        and result_name.group(1) in dataset_ids
    ):
      candidate = result_name.group(1)
    if candidate and candidate not in target_ids:
      target_ids.append(candidate)
  return target_ids


def _validate_exact_target_presence(
    target_ids: List[str],
    present_ids: set[str],
    sample_type: str,
    *,
    allow_partial: bool = False,
) -> List[str]:
  """Apply the canonical exact-selector missing/partial-match contract."""
  matched = [target for target in target_ids if target in present_ids]
  missing = [target for target in target_ids if target not in present_ids]
  if not matched:
    raise SampleSelectionError(
        f"No samples found with task_ids: {sample_type}",
        missing=missing,
        matched=matched,
    )
  if missing and not allow_partial:
    raise SampleSelectionError(
        "Sample IDs not found in this dataset:"
        f" {', '.join(missing)} (matched {len(matched)} of"
        f" {len(target_ids)} requested)",
        missing=missing,
        matched=matched,
    )
  return matched


def preflight_exact_sample_selection(reference: str, sample_type: str) -> None:
  """Validate exact task IDs by reading only the task ID column.

  A dataset can be large. Reading every task only to check a handful of IDs
  multiplies memory by every concurrent ``multiverse eval`` launcher, so this
  check never loads a task body. The runner still reads the selected dataset
  normally before execution.
  """
  dataset_ids = set(dataset_task_ids(reference))
  target_ids = _exact_selector_targets(sample_type, dataset_ids)
  _validate_exact_target_presence(target_ids, dataset_ids, sample_type)


def resolve_sample_selection(
    samples: List[Dict[str, Any]],
    sample_type: Optional[str],
    *,
    allow_partial: bool = False,
) -> List[Dict[str, Any]]:
  """Resolve a ``--samples`` selector against a dataset. Side-effect free.

  This is the single selection authority shared by the Click entry point
  (preflight, before the Docker build) and the runner (before run metadata,
  sample materialization, or workers). Both must reject invalid selections
  before writing artifacts or scheduling work.

  The selector is ``None`` for every task of the dataset, or a
  comma-separated list of ``task_id``s. A task may also be named as its
  result file is, ``<position>_<task_id>``.

  Raises ``SampleSelectionError`` when nothing matches, or — unless
  ``allow_partial`` — when only some of the named ids matched. Partial
  matching is opt-in precisely because silently running a subset is how a
  typo masquerades as a complete run.
  """
  if sample_type is None:
    return list(samples)

  sample_type = str(sample_type)

  # De-duplicate while preserving order so repeated IDs schedule one result
  # per sample and do not duplicate model calls.
  by_id = {}
  for sample in samples:
    by_id.setdefault(str(sample.get("task_id")), []).append(sample)
  target_ids = _exact_selector_targets(sample_type, by_id)

  selected: List[Dict[str, Any]] = []
  matched = _validate_exact_target_presence(
      target_ids, set(by_id), sample_type, allow_partial=allow_partial
  )
  for target in matched:
    selected.extend(by_id[target])
  return selected


def canonical_dumps(sample: Dict[str, Any]) -> str:
  """Serialize one sample to canonical JSON text (sorted keys, trailing nl)."""
  return json.dumps(sample, indent=2, sort_keys=True, ensure_ascii=True) + "\n"


def write_sample(
    dest_dir: str, sample: Dict[str, Any], *, overwrite: bool = False
) -> str:
  """Atomically write one sample's canonical JSON; return its path.

  Skips the write when the file already exists (content-addressing guarantees
  existing bytes are correct) unless ``overwrite``. Writes via a temp file +
  ``os.replace`` so a reader (or a ``docker -v`` mount) never observes a
  partial file, and concurrent writers converge on identical bytes.
  """
  path = os.path.join(dest_dir, f"{sample['sample_id']}.json")
  if not overwrite and os.path.exists(path):
    return path
  tmp = f"{path}.tmp.{os.getpid()}"
  with open(tmp, "w") as f:
    f.write(canonical_dumps(sample))
  os.replace(tmp, path)
  return path


@dataclasses.dataclass
class Extraction:
  """Result of a full extraction."""

  reference: str
  digest: str
  dest_dir: str
  samples: List[Dict[str, Any]]


def extract(
    reference: str,
    output_root,
    *,
    force: bool = False,
) -> Extraction:
  """Read ``reference`` and write ALL samples as canonical JSON to its dir."""
  reference = normalize_reference(reference)
  samples = parse_samples(reference)
  assign_sample_ids(samples)
  digest = dataset_digest(reference)
  dest = dataset_dir(output_root, reference, digest)
  os.makedirs(dest, exist_ok=True)
  for sample in samples:
    write_sample(dest, sample, overwrite=force)
  return Extraction(
      reference=reference,
      digest=digest,
      dest_dir=dest,
      samples=samples,
  )


def _cli(argv=None) -> int:
  parser = argparse.ArgumentParser(
      description=(
          "Write the tasks of a dataset as canonical per-sample JSON under a"
          " directory keyed by the dataset and schema hashes."
      )
  )
  parser.add_argument(
      "reference",
      help=(
          "Dataset reference: a Parquet file, a directory of Parquet files,"
          " or hf://datasets/<repository>[@<revision>]/<path>"
      ),
  )
  parser.add_argument(
      "--output_root",
      default=None,
      help="Root dir for sample dirs. Default: output/samples",
  )
  parser.add_argument(
      "--force",
      action="store_true",
      help="Rewrite sample files even if they already exist",
  )
  args = parser.parse_args(argv)

  output_root = args.output_root or str(SAMPLES_DIR)

  result = extract(args.reference, output_root, force=args.force)
  print(f"Extracted {len(result.samples)} samples -> {result.dest_dir}")
  return 0


if __name__ == "__main__":
  raise SystemExit(_cli())
