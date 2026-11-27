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

"""Public response projections for the task visualizer.

Diagnostics are untrusted text, including diagnostics read from cache files.
Only reviewed messages and exception categories are published. Execution inputs,
benchmark payloads, and private cache records are not rewritten by this module.
"""

import re

REPLAY_FIELDS = (
    "index",
    "name",
    "status",
    "arguments",
    "live_result",
    "recorded_result",
)
STATUS_FIELDS = (
    "status",
    "started_at",
    "modules",
    "final_source",
    "replay_skipped_reason",
)
COMPAT_FIELDS = (
    "services",
    "missing_in_apis",
    "missing_gui_app",
    "bundle_flavor",
    "bundle_apis_version",
)

# Full matches only: an exception cannot append arbitrary text to these messages.
_SAFE_MESSAGES = frozenset({
    "Operation failed.",
    "Environment preparation failed.",
    "Tool execution failed.",
    "Tool is not available in this environment.",
    "Playground request failed.",
    "Invalid playground API response.",
    "Sample must be a JSON object",
    "Missing environment_config",
    "Missing gold_trajectories",
    "gold_trajectories[0].steps missing or empty",
    "Task set has an empty 'tasks' list",
    (
        "task_id must be 1-128 characters and contain only letters, numbers,"
        " dots, underscores, or hyphens"
    ),
    "task_id cannot end with '.meta'",
    "Invalid sample ID",
    "env worker timed out after 600s",
    "No free port in the playground range",
    "Timed out waiting for the matching playground",
    "Playground belongs to a different sample or API environment",
    "upload-databases returned invalid JSON",
    "Invalid JSON in request body",
    "Missing 'state' in request body",
    "'calls' must be an array",
    (
        "Request body must be a JSON object mapping service names to database"
        " objects"
    ),
    "Service has no rollback-capable database",
    "Service has no writable database",
    "Unauthorized",
})

# These prefixes describe known failure sites; none of the suffix is returned.
_SUMMARIES = {
    "Steps are not in task JSON format": (
        "Steps are not in the supported sample format."
    ),
    "Duplicate task_id": "Duplicate task_id in task set.",
    "Unknown sample": "Unknown sample.",
    "Unknown environment": "Unknown environment.",
    "No environments configured": "No environments configured.",
    "No GUI bundle configured": (
        "No GUI bundle configured for this environment."
    ),
    "APIs directory is missing": "The configured APIs directory is missing.",
    "GUI bundle at ": "GUI bundle is incomplete; rebuild the GUI bundle.",
    "GUI bundle manifest": "GUI bundle manifest is invalid or unreadable.",
    "GUI bundle/API version mismatch": "GUI bundle/API version mismatch.",
    "GUI bundle does not match": (
        "GUI bundle services do not match the selected APIs."
    ),
    "None of the sample's services": (
        "No sample services match this API environment."
    ),
    "Playground failed to become healthy": (
        "Playground failed to become healthy."
    ),
    "Could not update playground state": "Could not update playground state.",
    "Could not load all playground state": (
        "Could not load all playground state."
    ),
    "upload-databases ->": "Could not load all playground state.",
    "Playground request failed": "Playground request failed.",
    "No running playground": "No running playground instance.",
    "No tool named ": "Tool is not available in this environment.",
    "Invalid parameters:": "Invalid tool parameters.",
}
_ERROR_TYPES = frozenset({
    "ValueError",
    "TypeError",
    "KeyError",
    "IndexError",
    "AttributeError",
    "RuntimeError",
    "OSError",
    "FileNotFoundError",
    "PermissionError",
    "ConnectionError",
    "TimeoutError",
    "ImportError",
    "ModuleNotFoundError",
    "ValidationError",
    "JSONDecodeError",
    "CalledProcessError",
})
_MISSING_MODULE = re.compile(
    r"(?:ModuleNotFoundError: )?No module named"
    r" '([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)'",
    re.ASCII,
)


def select(data: dict, fields: tuple[str, ...]) -> dict:
  """Select metadata fields without changing nested benchmark data."""
  return {key: data[key] for key in fields if key in data}


def diagnostic(value: object, fallback: str = "Operation failed.") -> str:
  """Summarize a diagnostic, never echoing an unreviewed exception suffix.

  Regex here recognizes a narrow diagnostic format, not whether an arbitrary
  string is a real credential. In particular, payment authorization fields and
  tool arguments/results do not pass through this function.
  """
  if not isinstance(value, str):
    return fallback
  if value in _SAFE_MESSAGES or value in _SUMMARIES.values():
    return value
  missing = _MISSING_MODULE.fullmatch(value)
  if missing and len(missing[1]) <= 128:
    return f"ModuleNotFoundError: No module named '{missing[1]}'"
  for prefix, summary in _SUMMARIES.items():
    if value.startswith(prefix):
      return summary
  # Worker errors ("Type: message") and the tool_error_text representation.
  category = re.match(
      r"(?:Tool execution failed: )?([A-Za-z]+):", value
  ) or re.match(
      r"An error occurred while executing the function:"
      r" \{['\"]([A-Za-z]+)['\"]:",
      value,
  )
  if category and category[1] in _ERROR_TYPES:
    return f"{category[1]}: operation failed."
  return fallback


def environment_status(status: dict) -> dict:
  out = select(status, STATUS_FIELDS)
  if "error" in status:
    out["error"] = diagnostic(
        status["error"], "Environment preparation failed."
    )
  if "replay_summary" in status:
    out["replay_summary"] = select(
        status["replay_summary"], ("total", "by_status")
    )
  return out


def replay_record(record: dict) -> dict:
  out = select(record, REPLAY_FIELDS)
  if "error" in record:
    out["error"] = diagnostic(record["error"], "Tool execution failed.")
  return out


def redact_known_value(value: object, secret: str) -> object:
  """Copy a public child response, redacting only its known runtime credential.

  This is applied after the child executes tools/state changes. It never changes
  the instance token, a cached snapshot, or arguments sent to the child.
  """
  if not secret:
    return value
  if isinstance(value, str):
    return value.replace(secret, "[REDACTED]")
  if isinstance(value, list):
    return [redact_known_value(item, secret) for item in value]
  if isinstance(value, dict):
    return {
        key.replace(secret, "[REDACTED]"): redact_known_value(item, secret)
        for key, item in value.items()
    }
  return value


def playground_payload(path: str, payload: dict, status: int) -> dict:
  """Project bundled GUI JSON at the public proxy, for both API generations."""
  if status >= 400 or "error" in payload:
    if path == "api/upload-databases" and isinstance(
        payload.get("errors"), dict
    ):
      return {
          "loaded_apps": payload.get("loaded_apps", []),
          "errors": {
              service: diagnostic(error, "Could not load all playground state.")
              for service, error in payload["errors"].items()
          },
      }
    return {
        "error": diagnostic(payload.get("error"), "Playground request failed.")
    }
  fields = {
      "health": ("status", "services_loaded"),
      "api/time": ("current_time", "is_overridden", "timezone_offset"),
      "api/config": ("mutation_warning_enabled",),
      "api/upload-databases": ("loaded_apps",),
  }
  if path in fields:
    return select(payload, fields[path])
  if path == "api/services":
    return {
        "services": [
            select(service, ("name", "tool_count", "tools"))
            for service in payload.get("services", [])
        ]
    }
  parts = path.split("/")
  if len(parts) >= 3 and parts[:2] == ["api", "services"]:
    if len(parts) == 3:
      return {
          **select(payload, ("name",)),
          "tools": [
              select(tool, ("name", "description", "parameters"))
              for tool in payload.get("tools", [])
          ],
      }
    action = parts[3:]
    if action == ["tools"]:
      return select(payload, ("tools",))
    if len(action) == 2 and action[0] == "tools":
      return select(payload, ("result",))
    if action in (["state"], ["state", "reset"]):
      return select(payload, ("state", "status", "service"))
    if action == ["batch"]:
      results = []
      for record in payload.get("results", []):
        out = select(record, ("success", "result"))
        if "error" in record:
          out["error"] = diagnostic(record["error"], "Tool execution failed.")
        results.append(out)
      return {"results": results}
  return {}
