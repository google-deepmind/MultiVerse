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

"""Canonical result filenames, version discovery, and destructive force wipe."""

from __future__ import annotations

import os
import re
from typing import Optional

# Each runner invocation stamps its results with one shared timestamp so a
# rerun writes a sibling instead of overwriting a prior result. An
# un-timestamped file counts as the oldest version.
RUN_TS_ENV = "MULTIVERSE_RUN_TS"
# The runner writes local-clock timestamps with the shape
# ``YYYYMMDD_HHMMSS_ffffff-{8 hex chars}``: the fractional component orders
# runs started in one second, while the nonce is a collision tie-breaker and
# does not encode chronology. The fraction and the nonce are each optional
# when parsing, so ``YYYYMMDD_HHMMSS`` and ``YYYYMMDD_HHMMSS-{8 hex chars}``
# are also valid result timestamps.
_RUN_TS_RE = re.compile(
    r"^(?P<second>\d{8}_\d{6})"
    r"(?:_(?P<fraction>\d{6}))?"
    r"(?:-(?P<nonce>[0-9a-f]{8}))?$"
)
_RESULT_TS_RE = re.compile(
    r"^(?P<sample>.+)\." r"(?P<ts>\d{8}_\d{6}(?:_\d{6})?(?:-[0-9a-f]{8})?)$"
)
# A sample ID is the position of the task in its dataset, written with five
# digits (more from position 100000 on), an underscore and the task ID
# (`assign_sample_ids` in multiverse/benchmark/tasks.py). The records that a
# run keeps beside its result files (`run_metadata.<run_ts>.json`,
# `outcome_report.<run_ts>.json`, `scoring_disagreements.json`) do not start
# this way.
_SAMPLE_ID_RE = re.compile(r"\d{5,}_.*")


_SUPPORTED_SOURCE_EXTENSION = ".ipynb"


def run_timestamp_sort_key(run_ts: Optional[str]) -> tuple[str, int, str, str]:
  """Return a chronological key for a run timestamp.

  A timestamp without the fractional component has no within-second
  chronology. Such timestamps keep a stable order and sort before the
  fractional form from the same second. An identifier that does not match
  the timestamp shape sorts lexically.
  """
  raw = str(run_ts or "")
  match = _RUN_TS_RE.fullmatch(raw)
  if match is None:
    return raw, -1, "", ""
  fraction = match.group("fraction")
  nonce = match.group("nonce") or ""
  if fraction is not None:
    return match.group("second"), 2, fraction, nonce
  return match.group("second"), 1 if nonce else 0, "", nonce


def clean_sample_id(sample_id: str) -> str:
  """Return the canonical sample ID: strip only the one supported source
  extension, never a generic filename extension.

  ``os.path.splitext()`` truncates at the *last* dot in the string, so it
  would cut any sample ID that contains a literal dot for other reasons
  (e.g. a versioned ``task_id`` like ``00001_case.v1``). That would desync
  the result filename from the JSON payload's own ``sample_id`` and make the
  result invisible to discovery
  (``list_json_files()``/``find_latest_result()`` require them to match).
  Mirrors the one other place a sample ID is derived from a source
  filename, ``benchmark/scheduler.py``'s ``_sample_identity()``.
  """
  if sample_id and sample_id.endswith(_SUPPORTED_SOURCE_EXTENSION):
    return sample_id[: -len(_SUPPORTED_SOURCE_EXTENSION)]
  return sample_id


def result_filename(sample_id: str, run_ts: Optional[str]) -> str:
  """Return the canonical result filename for one run timestamp."""
  base = clean_sample_id(sample_id)
  return f"{base}.{run_ts}.json" if run_ts else f"{base}.json"


def split_result_filename(filename: str):
  """Parse a result filename into ``(sample_id, run_ts | None)``.

  This is the one place that decides whether a file is a result file. A
  result file is `<sample_id>.<run_ts>.json`, or `<sample_id>.json` when it
  was written without a run timestamp, and its sample ID has the form
  `<position>_<task_id>`. Every other name gives None: a file that is not
  JSON, and a record that a run keeps in the same folder, such as
  `outcome_report.<run_ts>.json`.
  """
  if not filename.endswith(".json"):
    return None
  base = filename[: -len(".json")]
  match = _RESULT_TS_RE.match(base)
  sample, timestamp = (
      (match.group("sample"), match.group("ts")) if match else (base, None)
  )
  if _SAMPLE_ID_RE.fullmatch(sample) is None:
    return None
  return sample, timestamp


def result_versions_in_dir(directory: str) -> dict[str, tuple[str, ...]]:
  """Index published versions once, newest first within each sample."""
  try:
    names = os.listdir(directory)
  except OSError:
    return {}
  versions = {}
  for name in names:
    parsed = split_result_filename(name)
    if parsed:
      sample, timestamp = parsed
      versions.setdefault(sample, []).append(
          (run_timestamp_sort_key(timestamp), name)
      )
  return {
      sample: tuple(
          os.path.join(directory, name)
          for _, name in sorted(entries, reverse=True)
      )
      for sample, entries in versions.items()
  }


def find_latest_result(out_dir: str, sample_id: str) -> Optional[str]:
  """Return the newest published result for one sample, if any."""
  return next(iter(find_result_versions(out_dir, sample_id)), None)


def find_result_versions(out_dir: str, sample_id: str) -> tuple[str, ...]:
  """Return every published result for ``sample_id``, newest first."""
  return result_versions_in_dir(out_dir).get(clean_sample_id(sample_id), ())


def latest_results_in_dir(directory: str) -> dict[str, str]:
  """Map each sample ID to its newest published result path."""
  return {
      sample: versions[0]
      for sample, versions in result_versions_in_dir(directory).items()
  }


def wipe_sample_results(out_dir: str, sample_id: str) -> int:
  """Delete every published version for one sample for ``--force``.

  A missing directory or a result that another process already removed is
  already in the requested state. Any other inspection/deletion failure must
  abort the forced run: continuing would leave a prior result in the exact
  cell the caller explicitly asked to replace.
  """
  base = clean_sample_id(sample_id)
  removed = 0
  try:
    names = os.listdir(out_dir)
  except FileNotFoundError:
    return 0
  except OSError as error:
    raise RuntimeError(
        f"--force could not inspect prior results for sample {base}"
    ) from error
  for name in names:
    parsed = split_result_filename(name)
    if not parsed or parsed[0] != base:
      continue
    try:
      os.remove(os.path.join(out_dir, name))
      removed += 1
    except FileNotFoundError:
      # A concurrent cleanup reached the same requested end state.
      continue
    except OSError as error:
      raise RuntimeError(
          f"--force could not remove prior result {name}"
      ) from error
  return removed


def result_path(
    eval_name: str,
    sample_id: str,
    results_dir: Optional[str] = None,
):
  """Compute the folder of a run and the path of one of its result files."""
  base = str(results_dir) if results_dir else "results"
  out_dir = os.path.join(base, eval_name)
  run_ts = os.environ.get(RUN_TS_ENV)
  return out_dir, os.path.join(out_dir, result_filename(sample_id, run_ts))
