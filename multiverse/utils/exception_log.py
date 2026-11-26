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

"""Lightweight exception logger for MultiVerse containers.

The slim harness image copies this module at its canonical package path. Keep
it stdlib-only so that image does not need the rest of ``multiverse.utils``.

Captures exceptions to a JSONL file for post-run analysis by the host.
Each ``log_exception`` call appends one JSON line immediately
(no buffering) so records survive even if the process crashes later.

Typical usage::

    from multiverse.utils.exception_log import (
        configure as configure_exception_log,
        log_exception,
    )

    configure_exception_log("/content/results/_exceptions.jsonl")

    try:
        ...
    except Exception as e:
        log_exception(e, "tool_call", {"module": "gridwell_mail", "function": "send_email"})
        raise
"""

from datetime import datetime
from datetime import timezone
import json
import traceback

_log_path: str | None = None
_entry_count: int = 0
_MAX_ENTRIES: int = 2000

EXCEPTION_LOG_FILENAME = "_exceptions.jsonl"


def configure(output_path: str) -> None:
  """Set the output file path.  Call once at process startup."""
  global _log_path
  _log_path = output_path


def log_exception(
    exc: BaseException,
    phase: str,
    context: dict | None = None,
) -> None:
  """Append one exception record to the log file.

  Args:
      exc: The caught exception instance.
      phase: Logical phase where it happened — e.g. ``"tool_call"``,
          ``"code_execution"``, ``"setup"``, ``"assertion"``.
      context: Optional dict with extra info (tool_name, function, cell_num, …).
  """
  global _entry_count
  if _log_path is None or _entry_count >= _MAX_ENTRIES:
    return

  try:
    record = _build_record(exc, phase, context)
    with open(_log_path, "a") as f:
      f.write(json.dumps(record, default=str) + "\n")
    _entry_count += 1
  except Exception:
    pass  # Never crash the host process


def _build_record(exc: BaseException, phase: str, context: dict | None) -> dict:
  exc_type = type(exc)
  record: dict = {
      "timestamp": datetime.now(timezone.utc).isoformat(),
      "exception_type": exc_type.__name__,
      "exception_module": exc_type.__module__,
      "message": str(exc),
      "traceback": traceback.format_exception(exc),
      "phase": phase,
      "is_pydantic": _is_pydantic_error(exc),
  }
  if context:
    record["context"] = context
  # Extract structured pydantic error details when available.
  if record["is_pydantic"] and hasattr(exc, "errors"):
    try:
      record["pydantic_error_count"] = exc.error_count()
      record["pydantic_errors"] = exc.errors()
    except Exception:
      pass
  return record


def _is_pydantic_error(exc: BaseException) -> bool:
  """Detect pydantic ValidationError without importing pydantic."""
  return (
      type(exc).__name__ == "ValidationError"
      and "pydantic" in type(exc).__module__
  )
