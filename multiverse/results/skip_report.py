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

"""Print and persist an actionable summary of this run's skipped cases.

This module only reports fields already stored in result files. It never
changes skip classification, scoring, or rerun behavior.
"""

from collections import defaultdict
import json
import os
from pathlib import Path
import re
from typing import Any
from typing import Iterable
from typing import Mapping
from typing import Optional
from typing import Sequence

from multiverse.exceptions import EvaluationDisposition
from multiverse.results.paths import result_filename
from multiverse.utils.utc_time import utc_timestamp

_TRACE_START = re.compile(
    r"\n(?:Traceback \(most recent call last\):|During handling of the above"
    r" exception|\s*File \"/)",
    re.IGNORECASE,
)
_NORMALIZERS = (
    (
        re.compile(
            r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b",
            re.IGNORECASE,
        ),
        "<uuid>",
    ),
    (re.compile(r"localhost:\d+"), "localhost:<port>"),
    (re.compile(r"0x[0-9a-f]+", re.IGNORECASE), "<address>"),
)


def _has(text: str, markers: Iterable[str]) -> bool:
  return any(marker in text for marker in markers)


def _issue(key: str, title: str, action: str) -> dict[str, str]:
  return {"key": key, "title": title, "action": action}


def _provider(reason: str, experiment: Mapping[str, Any]) -> str:
  low = reason.lower()
  for name, markers in (
      ("OpenRouter", ("openrouter",)),
      ("Gemini", ("gemini", "google.genai", "google.api_core")),
      ("Anthropic", ("anthropic", "claude")),
      ("OpenAI", ("openai",)),
  ):
    if _has(low, markers):
      return name
  inferred = set()
  for field in ("action_model", "user_simulator_model", "verifier_model"):
    model = str(experiment.get(field) or "").lower()
    if "gemini" in model:
      inferred.add("Gemini")
    elif "claude" in model:
      inferred.add("Anthropic")
    elif "gpt" in model:
      inferred.add("OpenAI")
  # RESOURCE_EXHAUSTED is Google's quota status spelling and disambiguates a
  # mixed action/user simulator experiment without guessing from generic 429 text.
  if "resource_exhausted" in low and "Gemini" in inferred:
    return "Gemini"
  return next(iter(inferred)) if len(inferred) == 1 else "Provider"


def _structured_provider(value: Any) -> str:
  normalized = str(value or "unknown").lower()
  if normalized in {"google", "gemini"}:
    return "Gemini"
  if normalized == "anthropic":
    return "Anthropic"
  if normalized == "openai":
    return "OpenAI"
  if normalized == "openrouter":
    return "OpenRouter"
  return "Provider" if normalized == "unknown" else normalized.title()


def _validated_failure_disposition(value: Any) -> Optional[dict[str, Any]]:
  typed = EvaluationDisposition.from_mapping(value)
  return typed.to_record() if typed is not None else None


def _classify_structured_disposition(
    record: Mapping[str, Any],
) -> dict[str, str]:
  """Classify trusted fields without reading model/tool diagnostic prose."""
  disposition = str(record["disposition"])
  error_kind = str(record["error_kind"])
  provider = _structured_provider(record.get("provider"))
  status = record.get("http_status")
  readable_kind = error_kind.replace("_", " ")

  if disposition == "security_failure":
    return _issue(
        f"security_failure:{error_kind}",
        f"Security validation failed: {readable_kind}",
        "Inspect the trusted boundary/trace evidence and fix the integrity"
        " failure before rerunning; do not publish this cell.",
    )

  if status in {401, 402, 403} or _has(
      error_kind, ("auth", "credential", "permission", "api_key")
  ):
    return _issue(
        f"credentials:{provider.lower()}",
        f"{provider} credentials or access failed",
        f"Check or replace the {provider} API key and verify its permissions.",
    )

  if error_kind in {"rate_limit", "quota_exhausted"} or status == 429:
    action = (
        "Check or replace the Gemini API key and verify its quota and billing."
        if provider == "Gemini"
        else f"Check the {provider} API key, quota, and rate-limit window."
    )
    return _issue(
        f"quota_or_rate_limit:{provider.lower()}",
        f"{provider} API quota or rate limit",
        action,
    )

  if error_kind == "upstream_5xx" or (
      isinstance(status, int) and 500 <= status <= 599
  ):
    return _issue(
        f"provider_upstream:{provider.lower()}",
        f"{provider} upstream service failure",
        f"Check {provider} service health and retry the affected cases.",
    )

  if "timeout" in error_kind:
    return _issue(
        f"transient_timeout:{provider.lower()}",
        f"{provider} request timed out",
        "Inspect the adapter/control logs for the stalled phase, then retry.",
    )

  if error_kind in {"connection", "control_transport"}:
    return _issue(
        f"transient_connection:{error_kind}",
        "Trusted provider or harness transport failed",
        "Inspect the provider adapter and harness control logs, then retry.",
    )

  if error_kind in {"container_process_failed", "container_entrypoint_failed"}:
    return _issue(
        "container_process_failed",
        "Evaluation container process failed",
        "Inspect the runner/container logs and Docker daemon health.",
    )

  return _issue(
      f"{disposition}:{error_kind}",
      f"{disposition.replace('_', ' ').title()}: {readable_kind}",
      "Inspect the trusted structured failure fields and associated logs, fix"
      " the cause, then rerun.",
  )


def _normalized_reason(reason: str) -> str:
  text = re.sub(r"^OUTPUT_SKIPPED:\s*", "", reason.strip(), flags=re.IGNORECASE)
  text = _TRACE_START.split(text, maxsplit=1)[0]
  for pattern, replacement in _NORMALIZERS:
    text = pattern.sub(replacement, text)
  text = re.sub(r"\s+", " ", text).strip() or "Unknown error"
  return text if len(text) <= 240 else text[:237] + "..."


def classify_skip_reason(
    reason: str,
    skip_kind: Optional[str],
    experiment: Mapping[str, Any],
    failure_disposition: Optional[Mapping[str, Any]] = None,
) -> dict[str, str]:
  """Classify a structured disposition; use prose only when there is none."""
  structured = _validated_failure_disposition(failure_disposition)
  if structured is not None:
    return _classify_structured_disposition(structured)
  if failure_disposition is not None:
    return _issue(
        "invalid_failure_disposition",
        "Invalid structured failure disposition",
        "Inspect the result writer and container handoff; do not infer a skip"
        " diagnosis from the recorded prose.",
    )

  raw = reason or "Unknown error"
  low = raw.lower()
  provider = _provider(raw, experiment)

  if skip_kind == "container_died" or low.strip() == "(see log file)":
    return _issue(
        "container_died",
        "Evaluation container exited without a recorded cause",
        "Inspect the runner/container logs and Docker daemon health.",
    )
  if "embedding" in low and _has(
      low, ("resource_exhausted", "quota", "rate limit", "failed")
  ):
    return _issue(
        "embedding_service",
        "Embedding service failure",
        "Check the embedding API key, quota, and service availability.",
    )

  harness_context = _has(
      low, ("localhost", "harness", "hermes bridge", "mcp host")
  )
  if "failed to start on :" in low or "harness server failed" in low:
    return _issue(
        "harness_startup",
        "Harness server failed to start",
        "Inspect the runner and harness startup logs, fix the setup, then"
        " rerun.",
    )
  if harness_context and _has(
      low,
      (
          "connection refused",
          "connection failure",
          "max retries exceeded",
          "failed to establish a new connection",
          "remote end closed connection",
      ),
  ):
    return _issue(
        "harness_connection",
        "Local harness became unreachable",
        "Inspect the harness log for the preceding crash, then rerun.",
    )
  if "localhost" in low and _has(
      low, tuple(f"{code} server error" for code in (500, 502, 503, 504))
  ):
    return _issue(
        "harness_server_error",
        "Local harness returned a server error",
        "Inspect the harness log for the provider or process failure.",
    )
  if harness_context and _has(low, ("timed out", "timeout")):
    return _issue(
        "harness_timeout",
        "Local harness or control request timed out",
        "Inspect the harness and runner logs for the stalled operation.",
    )

  if _has(
      low,
      (
          "invalid api key",
          "api key not valid",
          "authentication",
          "unauthorized",
          "permission_denied",
          "permission denied",
          "invalid x-api-key",
          "error code: 401",
          "error code: 403",
      ),
  ):
    return _issue(
        f"credentials:{provider.lower()}",
        f"{provider} credentials or access failed",
        f"Check or replace the {provider} API key and verify its permissions.",
    )
  if _has(
      low,
      (
          "resource_exhausted",
          "rate limit",
          "ratelimiterror",
          "too many requests",
          "current quota",
          "quota exceeded",
          "error code: 429",
          '"code": 429',
      ),
  ):
    action = (
        "Check or replace the Gemini API key and verify its quota and billing."
        if provider == "Gemini"
        else f"Check the {provider} API key, quota, and rate-limit window."
    )
    return _issue(
        f"quota_or_rate_limit:{provider.lower()}",
        f"{provider} API quota or rate limit",
        action,
    )
  if _has(low, ("db init", "database init", "db_state", "database snapshot")):
    return _issue(
        "database",
        "Database setup or snapshot failed",
        "Inspect the result and harness log, fix the DB setup, then rerun.",
    )
  if _has(
      low,
      (
          "name resolution",
          "name or service not known",
          "server disconnected",
          "connection reset by peer",
          "network is unreachable",
          "network error",
      ),
  ):
    return _issue(
        "network",
        "Network or DNS failure",
        "Check host/container network and DNS connectivity, then rerun.",
    )

  summary = _normalized_reason(raw)
  return _issue(
      f"other:{summary.lower()}",
      summary,
      "Inspect the representative reason and listed logs, fix it, then rerun.",
  )


def collect_current_run_skips(
    results_dir: os.PathLike[str] | str,
    eval_name: str,
    run_ts: str,
    scheduled_tasks: Iterable[Mapping[str, Any]],
    run_config: Mapping[str, Any],
    error_details: Sequence[Mapping[str, Any]] = (),
) -> list[dict[str, Any]]:
  """Read only skipped results scheduled and produced by this invocation."""
  logs = {
      (str(error.get("sample_id")), str(error.get("model"))): error.get(
          "log_path"
      )
      for error in error_details
  }
  occurrences = []
  for task in scheduled_tasks:
    task_id = str(task["sample_id"])
    action_model = str(task["action_model"])
    path = (
        Path(results_dir)
        / eval_name
        / str(task["model_dir"])
        / result_filename(task_id, run_ts)
    )
    try:
      result = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
      continue
    if result.get("skipped") is not True:
      continue
    experiment = {
        "eval_name": eval_name,
        "action_model": action_model,
        "user_simulator_model": run_config.get("user_simulator_model"),
        "verifier_model": run_config.get("verifier_model"),
        "harness": run_config.get("harness"),
        "agent": run_config.get("agent"),
    }
    reason = str(result.get("skip_reason") or "Unknown error")
    raw_disposition = result.get("failure_disposition")
    failure_disposition = _validated_failure_disposition(raw_disposition)
    if "failure_disposition" in result and failure_disposition is None:
      issue = _issue(
          "invalid_failure_disposition",
          "Invalid structured failure disposition",
          "Inspect the result writer and container handoff; do not infer a"
          " skip diagnosis from the recorded prose.",
      )
    elif failure_disposition is not None and result.get("skip_kind") not in {
        None,
        failure_disposition["disposition"],
    }:
      issue = _issue(
          "failure_disposition_mismatch",
          "Skip kind disagrees with structured failure disposition",
          "Inspect the result writer and container handoff before publishing.",
      )
    else:
      issue = classify_skip_reason(
          reason,
          result.get("skip_kind"),
          experiment,
          failure_disposition,
      )
    occurrences.append({
        "task_id": task_id,
        "skip_kind": result.get("skip_kind"),
        "reason": reason,
        "issue_key": issue["key"],
        "issue_title": issue["title"],
        "suggested_action": issue["action"],
        "failure_disposition": failure_disposition,
        "experiment": experiment,
        "result_path": str(path),
        "log_path": logs.get((task_id, action_model)),
    })
  return occurrences


def group_skip_occurrences(
    occurrences: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
  grouped = defaultdict(list)
  for occurrence in occurrences:
    grouped[str(occurrence["issue_key"])].append(dict(occurrence))
  groups = []
  for key, members in grouped.items():
    members.sort(key=lambda item: str(item["task_id"]))
    groups.append({
        "key": key,
        "title": members[0]["issue_title"],
        "suggested_action": members[0]["suggested_action"],
        "count": len(members),
        "occurrences": members,
    })
  return sorted(groups, key=lambda group: (-group["count"], group["title"]))


def _cell(value: Any) -> str:
  return (
      "—"
      if value is None or value == ""
      else str(value).replace("|", "\\|").replace("\n", " ")
  )


def render_skip_report(
    eval_name: str,
    run_ts: str,
    scheduled_count: int,
    run_config: Mapping[str, Any],
    groups: Sequence[Mapping[str, Any]],
) -> str:
  skipped_count = sum(int(group["count"]) for group in groups)
  lines = [
      "# Skipped Cases Report",
      "",
      f"- Evaluation: `{eval_name}`",
      f"- Run timestamp: `{run_ts}`",
      f"- Generated at: `{utc_timestamp()}`",
      f"- Scheduled task/model cases: {scheduled_count}",
      f"- Skipped cases: {skipped_count}",
      f"- Distinct issues: {len(groups)}",
      f"- Harness: `{run_config.get('harness') or 'none'}`",
      f"- Agent: `{run_config.get('agent') or 'unknown'}`",
      (
          "- User simulator model:"
          f" `{run_config.get('user_simulator_model') or 'unknown'}`"
      ),
      f"- Verifier model: `{run_config.get('verifier_model') or 'unknown'}`",
      "",
  ]
  if run_config.get("command"):
    lines += ["## Command", "", f"```text\n{run_config['command']}\n```", ""]
  if not groups:
    lines += [
        "## Summary",
        "",
        "No cases produced by this invocation were marked `skipped: true`.",
        "",
    ]
    return "\n".join(lines)

  lines += [
      "## Deduplicated summary",
      "",
      "| Issue | Cases | Suggested action |",
      "|---|---:|---|",
  ]
  for group in groups:
    lines.append(
        f"| {_cell(group['title'])} | {group['count']} |"
        f" {_cell(group['suggested_action'])} |"
    )
  lines.append("")
  for number, group in enumerate(groups, 1):
    lines += [
        f"## {number}. {group['title']} ({group['count']} case(s))",
        "",
        f"Suggested action: {group['suggested_action']}",
        "",
        (
            "| Task ID | Action model | User simulator model | Verifier model |"
            " Harness | Agent | Disposition | Provider | Error kind | HTTP |"
            " Result | Log |"
        ),
        "|---|---|---|---|---|---|---|---|---|---:|---|---|",
    ]
    for occurrence in group["occurrences"]:
      experiment = occurrence["experiment"]
      disposition = occurrence.get("failure_disposition") or {}
      values = (
          occurrence["task_id"],
          experiment.get("action_model"),
          experiment.get("user_simulator_model"),
          experiment.get("verifier_model"),
          experiment.get("harness"),
          experiment.get("agent"),
          disposition.get("disposition") or occurrence.get("skip_kind"),
          disposition.get("provider"),
          disposition.get("error_kind"),
          disposition.get("http_status"),
          occurrence.get("result_path"),
          occurrence.get("log_path"),
      )
      lines.append("| " + " | ".join(_cell(value) for value in values) + " |")
    reason = str(group["occurrences"][0]["reason"]).replace("```", "` ` `")
    lines += [
        "",
        "Representative recorded reason:",
        "",
        f"```text\n{reason}\n```",
        "",
    ]
  return "\n".join(lines)


def write_skip_report(
    results_dir: os.PathLike[str] | str,
    eval_name: str,
    run_ts: str,
    scheduled_tasks: Sequence[Mapping[str, Any]],
    run_config: Mapping[str, Any],
    error_details: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
  occurrences = collect_current_run_skips(
      results_dir,
      eval_name,
      run_ts,
      scheduled_tasks,
      run_config,
      error_details,
  )
  groups = group_skip_occurrences(occurrences)
  report = render_skip_report(
      eval_name, run_ts, len(scheduled_tasks), run_config, groups
  )
  path = Path(results_dir) / eval_name / f"skip_report.{run_ts}.md"
  path.parent.mkdir(parents=True, exist_ok=True)
  temporary = path.with_name(f"{path.name}.tmp.{os.getpid()}")
  try:
    temporary.write_text(report, encoding="utf-8")
    os.replace(temporary, path)
  except BaseException:
    temporary.unlink(missing_ok=True)
    raise

  print("\n" + "=" * 80)
  print(
      f"SKIPPED CASE SUMMARY: {len(occurrences)}/{len(scheduled_tasks)}"
      " scheduled case(s)"
  )
  print("=" * 80)
  if not groups:
    print("No cases produced by this invocation were marked skipped.")
  for number, group in enumerate(groups, 1):
    task_ids = [str(item["task_id"]) for item in group["occurrences"]]
    shown = ", ".join(task_ids[:5])
    if len(task_ids) > 5:
      shown += f", ... (+{len(task_ids) - 5} more)"
    print(f"{number}. {group['title']} — {group['count']} case(s)")
    print(f"   Action: {group['suggested_action']}")
    print(f"   Tasks: {shown}")
  print(f"Detailed report: {path}")
  print("=" * 80 + "\n")

  return {
      "path": str(path),
      "scheduled_cases": len(scheduled_tasks),
      "skipped_cases": len(occurrences),
      "distinct_issues": len(groups),
  }
