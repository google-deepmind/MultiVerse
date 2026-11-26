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

"""Env worker lifecycle: spawn, track status, cache results by content hash."""

import hashlib
import json
from pathlib import Path
import subprocess
import threading
import time
import uuid

from . import output
from . import samples
from . import settings

_WORKER = Path(__file__).resolve().parent / "env_worker.py"

# cache_key -> {"status": pending|running|done|error, "error": str|None,
#               "started_at": float, "cache_key": str}
#
# The cache key includes both sample content and the API environment. Keying by
# sample ID alone lets one environment worker overwrite the status of another
# worker for the same sample.
_jobs: dict[str, dict] = {}
_lock = threading.Lock()


def _cache_key_for_bytes(raw: bytes, apis_dir: str) -> str:
  h = hashlib.sha256()
  h.update(len(raw).to_bytes(8, "big"))
  h.update(raw)
  h.update(b"\0")
  h.update(str(Path(apis_dir).resolve()).encode())
  return h.hexdigest()[:24]


def _cache_key(sample_id: str, apis_dir: str) -> str:
  return _cache_key_for_bytes(
      samples.sample_path(sample_id).read_bytes(), apis_dir
  )


def cache_key_for(sample_id: str, apis_dir: str) -> str:
  """Stable sample-content + API-environment identity for reuse decisions."""
  return _cache_key(sample_id, apis_dir)


def _cache_file(cache_key: str) -> Path:
  return settings.ENV_CACHE_DIR / f"{cache_key}.json"


def _read_cache(path: Path) -> dict | None:
  if not path.is_file():
    return None
  try:
    data = json.loads(path.read_text())
    if not isinstance(data, dict):
      raise ValueError("cache root is not an object")
    return data
  except (OSError, ValueError, json.JSONDecodeError):
    # A killed worker may have left a truncated cache. Remove it so the next
    # start request recomputes the result instead of failing forever.
    path.unlink(missing_ok=True)
    return None


def _write_private(path: Path, data: bytes) -> None:
  path.write_bytes(data)
  path.chmod(0o600)


def result_for(sample_id: str, apis_dir: str) -> dict | None:
  return _read_cache(_cache_file(_cache_key(sample_id, apis_dir)))


def status_of(sample_id: str, apis_dir: str) -> dict:
  key = _cache_key(sample_id, apis_dir)
  with _lock:
    job = _jobs.get(key)
  if job and job["status"] == "running":
    return {"status": "running", "started_at": job["started_at"]}
  if job and job["status"] == "error":
    return {
        "status": "error",
        "error": output.diagnostic(
            job.get("error"), "Environment preparation failed."
        ),
    }
  f = _cache_file(key)
  data = _read_cache(f)
  if data is not None:
    if data.get("error"):
      return {
          "status": "error",
          "error": output.diagnostic(
              data["error"], "Environment preparation failed."
          ),
      }
    result = {
        "status": "done",
        "modules": data.get("modules", []),
        "replay_summary": _replay_summary(data.get("replay_log", [])),
    }
    if data.get("replay_skipped_reason"):
      result["replay_skipped_reason"] = (
          "Reference snapshots only; replay was not run."
      )
    return result
  return {"status": "pending"}


def _replay_summary(log: list[dict]) -> dict:
  counts: dict[str, int] = {}
  for r in log:
    counts[r.get("status", "unknown")] = counts.get(r.get("status"), 0) + 1
  return {"total": len(log), "by_status": counts}


def start(sample_id: str, apis_dir: str, force: bool = False) -> dict:
  sample_bytes = samples.sample_path(sample_id).read_bytes()
  key = _cache_key_for_bytes(sample_bytes, apis_dir)
  out_file = _cache_file(key)
  if not force and _read_cache(out_file) is not None:
    return status_of(sample_id, apis_dir)
  with _lock:
    job = _jobs.get(key)
    if job and job["status"] == "running":
      return {"status": "running", "started_at": job["started_at"]}
    # The uploaded sample can be replaced while this worker is starting. Give
    # the worker an immutable copy of the exact bytes used to derive `key`, so
    # a new upload cannot poison an older cache entry.
    sample_snapshot = settings.ENV_CACHE_DIR / f".{key}.{uuid.uuid4().hex}.json"
    _write_private(sample_snapshot, sample_bytes)
    job = {
        "status": "running",
        "cache_key": key,
        "started_at": time.time(),
        "error": None,
    }
    _jobs[key] = job

  def run():
    api_root = str(Path(apis_dir) / "APIs")
    tmp_out = settings.ENV_CACHE_DIR / f".{key}.{uuid.uuid4().hex}.tmp"
    published = False
    try:
      proc = subprocess.run(
          [
              settings.VIZ_WORKER_PYTHON,
              str(_WORKER),
              str(sample_snapshot),
              api_root,
              str(tmp_out),
          ],
          capture_output=True,
          text=True,
          timeout=600,
          env=settings.sanitized_subprocess_env(),
      )
      if tmp_out.is_file():
        data = json.loads(tmp_out.read_text())
        if not isinstance(data, dict):
          raise ValueError("env worker output must be a JSON object")
        if proc.returncode != 0 and not data.get("error"):
          raise RuntimeError((proc.stderr or "env worker failed")[-2000:])
        tmp_out.chmod(0o600)
        tmp_out.replace(out_file)
        published = True
        status, error = "done", None
        if data.get("error"):
          status, error = "error", data["error"]
      else:
        status = "error"
        error = (proc.stderr or "worker produced no output")[-2000:]
    except subprocess.TimeoutExpired:
      status, error = "error", "env worker timed out after 600s"
    except Exception as e:  # noqa: BLE001
      status, error = "error", f"{type(e).__name__}: {e}"
    finally:
      if status == "error" and not published:
        # A forced refresh may have an older successful cache. Publish failure
        # even when the worker timed out or crashed before writing its output,
        # so another server process cannot mistake that old cache for success.
        try:
          _write_private(tmp_out, json.dumps({"error": error}).encode())
          tmp_out.replace(out_file)
        except OSError as cache_error:
          try:
            out_file.unlink(missing_ok=True)
          except OSError:
            pass
          error = f"{error}; cannot persist failed cache: {cache_error}"
      sample_snapshot.unlink(missing_ok=True)
      tmp_out.unlink(missing_ok=True)
    with _lock:
      if _jobs.get(key) is job:
        job.update(status=status, error=error)

  threading.Thread(target=run, daemon=True).start()
  return {"status": "running", "started_at": job["started_at"]}
