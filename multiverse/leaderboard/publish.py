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

"""Sends a leaderboard submission: opens the pull request with its two files."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import time
from typing import Any
from typing import Callable
import urllib.error
import urllib.request

from multiverse.leaderboard import submission_format as fmt

LEADERBOARD_REPOSITORY = "multiverse-benchmark/multiverse-benchmark.github.io"
# What the submitter confirms by ticking the boxes of the pull request.
CONFIRMATIONS = (
    (
        "Nothing that comes from the benchmark was changed: the tasks and the"
        " content they give the agent (the user query and the developer"
        " instructions), the tools and simulated services, the user simulator"
        " and its prompt, the verifiers and their prompts, and the scoring. Any"
        " change to the agent is declared as a method."
    ),
    (
        "Each task has one scored attempt; tasks were run again only after an"
        " infrastructure failure."
    ),
)
_API = "https://api.github.com"
_USER_AGENT = "multiverse-submit"
# Seconds a request may stay without an answer. The trajectory archive is sent
# in one request that can be over a hundred megabytes.
_TIMEOUT = 60
_ARCHIVE_TIMEOUT = 900
# How often a step in a fork is tried again, two seconds apart.
_FORK_ATTEMPTS = 30


class PublishError(RuntimeError):
  """A submission could not be sent."""


def github_token() -> str | None:
  """Return a GitHub token from the environment or the GitHub CLI."""
  for name in ("GITHUB_TOKEN", "GH_TOKEN"):
    if os.environ.get(name):
      return os.environ[name]
  try:
    token = subprocess.run(
        ["gh", "auth", "token"], capture_output=True, text=True, check=True
    ).stdout.strip()
  except (OSError, subprocess.CalledProcessError):
    return None
  return token or None


def _github(token: str) -> Callable[..., tuple[int, Any]]:
  def call(
      method: str,
      path: str,
      body: dict | None = None,
      *,
      timeout: float = _TIMEOUT,
  ) -> tuple[int, Any]:
    request = urllib.request.Request(
        _API + path,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": _USER_AGENT,
        },
    )
    try:
      with urllib.request.urlopen(request, timeout=timeout) as response:
        text = response.read().decode()
        return response.status, json.loads(text) if text else None
    except urllib.error.HTTPError as error:
      text = error.read().decode(errors="replace")
      try:
        return error.code, json.loads(text)
      except ValueError:
        return error.code, {"message": text[:200]}
    except (urllib.error.URLError, OSError) as error:
      raise PublishError(f"GitHub cannot be reached: {error}") from error

  return call


def _expect(result: tuple[int, Any], what: str, *statuses: int) -> Any:
  status, body = result
  if status not in (statuses or (200, 201)):
    message = body.get("message") if isinstance(body, dict) else body
    raise PublishError(f"GitHub refused to {what}: {status} {message}")
  return body


def pull_request_body(document: dict) -> str:
  """Describe a submission for the reader of its pull request."""
  entry, run, summary = document["entry"], document["run"], document["summary"]
  rate = lambda cell: f"{100 * cell['passed'] / cell['scored']:.1f}"
  # A "|" in a name would end a cell of the table.
  cell = lambda text: str(text).replace("|", "\\|")
  lines = [
      (
          f"Leaderboard submission for the {document['split']} set of"
          f" {document['release']}, written by `multiverse submit`."
      ),
      "",
      "| | |",
      "| --- | --- |",
      (
          f"| Model | {cell(entry['model']['name'])}"
          f" ({cell(entry['model']['developer'])},"
          f" {entry['model']['access']}) |"
      ),
      *(
          [
              f"| Method | {cell(entry['method']['name'])}"
              + (
                  f" ({cell(entry['method']['url'])})"
                  if "url" in entry["method"]
                  else ""
              )
              + " |"
          ]
          if "method" in entry
          else []
      ),
      f"| Harness | {entry['harness']} |",
      f"| Submitter | {cell(entry['submitter']['name'])} |",
      (
          "| Tasks run again after a scored result |"
          f" {fmt.attempt_totals(document['tasks'])['rerun_after_score']} |"
      ),
      (
          "| Tasks retried after an infrastructure failure |"
          f" {fmt.attempt_totals(document['tasks'])['retried_after_skip']} |"
      ),
      (
          "| Limit on one model request | "
          + ", ".join(
              f"{limit} s" for limit in run["model_call_timeout_seconds"]
          )
          + " |"
      ),
      (
          "| Score file |"
          f" `{fmt.score_file_path(document['release'], entry['id'])}` |"
      ),
      (
          "| Trajectory archive |"
          f" `{fmt.archive_path(document['release'], entry['id'])}`,"
          f" {document['trajectories']['bytes'] / (1024 * 1024):.1f} MB,"
          f" sha256 `{document['trajectories']['sha256']}` |"
      ),
      "",
      "| Average | " + " | ".join(fmt.SETTINGS) + " |",
      "| --- | " + " | ".join("---" for _ in fmt.SETTINGS) + " |",
      f"| {rate(summary['Average'])} | "
      + " | ".join(rate(summary[setting]) for setting in fmt.SETTINGS)
      + " |",
      "",
      (
          "Success rate in percent. The check of this repository confirms the"
          " numbers against the score file and the trajectory archive."
      ),
      "",
      "## Submission policy",
      "",
      (
          "Tick each box to confirm it. A maintainer merges the pull request"
          " only when every box is ticked; if one does not apply, say why in a"
          " comment."
      ),
      "",
  ]
  lines += [f"- [ ] {confirmation}" for confirmation in CONFIRMATIONS]
  return "\n".join(lines) + "\n"


def _read_archive(document: dict, path: str) -> bytes:
  """Return the trajectory archive, after comparing it with its score file."""
  try:
    size = os.path.getsize(path)
  except OSError as error:
    raise PublishError(
        f"The trajectory archive {path} cannot be read: {error}"
    ) from error
  megabytes = lambda number: f"{number / (1024 * 1024):.1f} MB"
  if size > fmt.MAX_ARCHIVE_BYTES:
    raise PublishError(
        f"The trajectory archive is {megabytes(size)}; the leaderboard"
        " repository takes an archive of at most"
        f" {megabytes(fmt.MAX_ARCHIVE_BYTES)}."
    )
  with open(path, "rb") as handle:
    data = handle.read()
  named = document["trajectories"]
  if (len(data), hashlib.sha256(data).hexdigest()) != (
      named["bytes"],
      named["sha256"],
  ):
    raise PublishError(
        f"{path} is not the trajectory archive that the score file names (its"
        " size or sha256 differs). Run `multiverse submit` again; it writes"
        " both files."
    )
  return data


def open_pull_request(
    document: dict,
    score_file: bytes,
    archive: str,
    repository: str,
    token: str,
    *,
    call: Callable[..., tuple[int, Any]] | None = None,
    wait: Callable[[float], None] = time.sleep,
) -> str:
  """Open the pull request that adds a submission; return its address.

  A submission is two files, the score file and the trajectory archive that
  `archive` is the path of. One commit adds both, or replaces those of an
  entry that is corrected. The commit goes to a branch of the submitter's fork
  of the leaderboard repository, or to a branch of the repository itself when
  the token can write to it.
  """
  archive_data = _read_archive(document, archive)
  call = call or _github(token)
  entry_id = document["entry"]["id"]
  release = document["release"]
  _expect(call("GET", "/user"), "accept the token")
  target = _expect(call("GET", f"/repos/{repository}"), f"read {repository}")
  base = target["default_branch"]
  if (target.get("permissions") or {}).get("push"):
    head = repository
  else:
    fork = _expect(
        call(
            "POST", f"/repos/{repository}/forks", {"default_branch_only": True}
        ),
        f"fork {repository}",
        200,
        201,
        202,
    )
    head = fork["full_name"]
  # The commit is made on the leaderboard's newest commit, also in a fork.
  start = _expect(
      call("GET", f"/repos/{repository}/git/ref/heads/{base}"),
      f"read the {base} branch of {repository}",
  )["object"]["sha"]
  start_tree = _expect(
      call("GET", f"/repos/{repository}/git/commits/{start}"),
      f"read the newest commit of {repository}",
  )["tree"]["sha"]

  def settled(step: Callable[[], tuple[int, Any]], what: str) -> Any:
    """Run one step in `head`, again while a fork is not ready for it.

    A fork made a moment ago is not ready at once, and one made earlier may
    not have the leaderboard's newest commit until it is brought up to date.
    """
    result = step()
    if head != repository:
      for attempt in range(_FORK_ATTEMPTS):
        # A refused token does not change by waiting.
        if result[0] in (201, 401, 403):
          break
        if attempt == 2:
          call("POST", f"/repos/{head}/merge-upstream", {"branch": base})
        wait(2)
        result = step()
      if result[0] not in (201, 401, 403):
        message = (result[1] or {}).get("message", result[0])
        raise PublishError(
            f"GitHub could not {what} in your fork {head} ({message}). If the"
            f" fork is out of date with {repository}, delete it on GitHub and"
            " run the command again."
        )
    return _expect(result, f"{what} in {head}", 201)

  def blob(data: bytes, **options) -> Callable[[], tuple[int, Any]]:
    body = {"content": base64.b64encode(data).decode(), "encoding": "base64"}
    return lambda: call("POST", f"/repos/{head}/git/blobs", body, **options)

  paths = {
      # The score file first: it is small, and shows whether a fork is ready
      # before the archive is sent.
      fmt.score_file_path(release, entry_id): settled(
          blob(score_file), "store the score file"
      )["sha"],
      fmt.archive_path(release, entry_id): _expect(
          blob(archive_data, timeout=_ARCHIVE_TIMEOUT)(),
          f"store the trajectory archive in {head}",
          201,
      )["sha"],
  }
  model = fmt.entry_name(document["entry"])
  title = (
      f"Leaderboard submission: {model} ({document['entry']['harness']},"
      f" {release} {document['split']})"
  )
  tree = settled(
      lambda: call(
          "POST",
          f"/repos/{head}/git/trees",
          {
              "base_tree": start_tree,
              "tree": [
                  {"path": path, "mode": "100644", "type": "blob", "sha": sha}
                  for path, sha in paths.items()
              ],
          },
      ),
      "add the two files to the leaderboard's newest commit",
  )["sha"]
  commit = settled(
      lambda: call(
          "POST",
          f"/repos/{head}/git/commits",
          {"message": title, "tree": tree, "parents": [start]},
      ),
      "commit the submission",
  )["sha"]
  branch = (
      f"submission/{entry_id}-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}"
  )
  settled(
      lambda: call(
          "POST",
          f"/repos/{head}/git/refs",
          {"ref": f"refs/heads/{branch}", "sha": commit},
      ),
      f"create the branch {branch}",
  )
  owner = head.split("/")[0]
  pull = _expect(
      call(
          "POST",
          f"/repos/{repository}/pulls",
          {
              "title": title,
              "head": branch if head == repository else f"{owner}:{branch}",
              "base": base,
              "body": pull_request_body(document),
              "maintainer_can_modify": True,
          },
      ),
      "open the pull request",
      201,
  )
  return pull["html_url"]
