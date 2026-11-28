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

"""Sends a leaderboard submission: uploads the archive, opens the pull request."""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import subprocess
import time
from typing import Any
from typing import Callable
import urllib.error
import urllib.parse
import urllib.request

from multiverse.leaderboard import submission_format as fmt

LEADERBOARD_REPOSITORY = "multiverse-benchmark/multiverse-benchmark.github.io"
ARCHIVE_NAME = "trajectories.tar.gz"
_API = "https://api.github.com"
_USER_AGENT = "multiverse-submit"


class PublishError(RuntimeError):
  """A submission could not be sent."""


def submission_path(release: str, entry_id: str) -> str:
  """Return the path of a score file in the leaderboard repository."""
  return f"submissions/{release}/{entry_id}.json"


def upload_archive(path: str, repository: str, entry_id: str) -> str:
  """Upload the trajectory archive to a Hugging Face dataset repository.

  Creates the repository when it does not exist. Returns an address that
  names the uploaded commit, so the file behind it cannot change later.
  """
  from huggingface_hub import HfApi

  api = HfApi()
  try:
    api.create_repo(repository, repo_type="dataset", exist_ok=True)
    commit = api.upload_file(
        path_or_fileobj=path,
        path_in_repo=f"{entry_id}/{ARCHIVE_NAME}",
        repo_id=repository,
        repo_type="dataset",
        commit_message=f"MultiVerse trajectories of {entry_id}",
    )
  except Exception as error:  # noqa: BLE001 - every Hub failure ends the upload
    raise PublishError(
        f"The upload to the Hub repository {repository} failed:"
        f" {type(error).__name__}: {str(error).splitlines()[0][:200]}. Log in"
        " with `hf auth login` (a token with write access), or upload the"
        " archive yourself and pass --trajectories_url."
    ) from error
  revision = getattr(commit, "oid", None) or "main"
  return (
      f"https://huggingface.co/datasets/{repository}/resolve/{revision}/"
      f"{urllib.parse.quote(entry_id)}/{ARCHIVE_NAME}"
  )


def verify_archive_url(url: str, sha256: str, size: int) -> None:
  """Download the archive from its public address and compare it."""
  digest = hashlib.sha256()
  received = 0
  try:
    # Text that is no address raises ValueError here, before any download.
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(request, timeout=120) as response:
      while True:
        chunk = response.read(1 << 20)
        if not chunk:
          break
        received += len(chunk)
        if received > size:
          break
        digest.update(chunk)
  except (
      urllib.error.URLError,
      http.client.HTTPException,
      OSError,
      ValueError,
  ) as error:
    raise PublishError(
        f"The trajectory archive cannot be downloaded from {url} without"
        f" signing in: {error}. The address must be public and must return the"
        " file itself, not a page about it."
    ) from error
  if received != size or digest.hexdigest() != sha256:
    raise PublishError(
        f"The file at {url} is not the trajectory archive of this submission"
        " (its size or sha256 differs). Upload the archive that"
        " `multiverse submit` wrote, and give the address of the file itself."
    )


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
  def call(method: str, path: str, body: dict | None = None) -> tuple[int, Any]:
    request = urllib.request.Request(
        _API + path,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": _USER_AGENT,
        },
    )
    try:
      with urllib.request.urlopen(request, timeout=60) as response:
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
  lines = [
      (
          f"Leaderboard submission for the {document['split']} set of"
          f" {document['release']}, written by `multiverse submit`."
      ),
      "",
      "| | |",
      "| --- | --- |",
      (
          f"| Model | {entry['model']['name']} ({entry['model']['developer']},"
          f" {entry['model']['access']}) |"
      ),
      f"| Harness | {entry['harness']} |",
      f"| Submitter | {entry['submitter']['name']} |",
      (
          "| Code |"
          f" {', '.join(commit[:12] for commit in run['code']['commits'])} |"
      ),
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
      f"| Trajectories | {document['trajectories']['url']} |",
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
  ]
  changed = run["code"].get("changed_paths")
  if changed:
    lines += ["", "Paths that differ from the public code:", ""]
    lines += [f"- `{path}`" for path in changed[:50]]
  elif changed is None:
    lines += [
        "",
        (
            "The difference between the code of the run and the public code was"
            " not determined."
        ),
    ]
  return "\n".join(lines) + "\n"


def open_pull_request(
    document: dict,
    score_file: bytes,
    repository: str,
    token: str,
    *,
    call: Callable[..., tuple[int, Any]] | None = None,
    wait: Callable[[float], None] = time.sleep,
) -> str:
  """Open the pull request that adds a score file; return its address.

  The file is committed to a branch of the submitter's fork of the
  leaderboard repository, or to a branch of the repository itself when the
  token can write to it.
  """
  call = call or _github(token)
  entry_id = document["entry"]["id"]
  path = submission_path(document["release"], entry_id)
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
  # The branch starts at the leaderboard's newest commit, also in a fork.
  start = _expect(
      call("GET", f"/repos/{repository}/git/ref/heads/{base}"),
      f"read the {base} branch of {repository}",
  )["object"]["sha"]
  branch = (
      f"submission/{entry_id}-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}"
  )
  new_branch = {"ref": f"refs/heads/{branch}", "sha": start}
  created = call("POST", f"/repos/{head}/git/refs", new_branch)
  if head != repository:
    # A fork made a moment ago is not ready at once, and one made earlier may
    # not have the newest commit until it is brought up to date.
    for attempt in range(30):
      # A refused token does not change by waiting.
      if created[0] in (201, 401, 403):
        break
      if attempt == 2:
        call("POST", f"/repos/{head}/merge-upstream", {"branch": base})
      wait(2)
      created = call("POST", f"/repos/{head}/git/refs", new_branch)
    if created[0] not in (201, 401, 403):
      message = (created[1] or {}).get("message", created[0])
      raise PublishError(
          f"The branch could not be created in your fork {head} ({message})."
          f" If the fork is out of date with {repository}, delete it on"
          " GitHub and run the command again."
      )
  _expect(created, f"create the branch {branch} in {head}", 201)
  status, existing = call(
      "GET", f"/repos/{head}/contents/{urllib.parse.quote(path)}?ref={branch}"
  )
  model = document["entry"]["model"]["name"]
  title = (
      f"Leaderboard submission: {model} ({document['entry']['harness']},"
      f" {document['release']} {document['split']})"
  )
  _expect(
      call(
          "PUT",
          f"/repos/{head}/contents/{urllib.parse.quote(path)}",
          {
              "message": title,
              "content": base64.b64encode(score_file).decode(),
              "branch": branch,
              **({"sha": existing["sha"]} if status == 200 else {}),
          },
      ),
      f"commit {path}",
      200,
      201,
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
