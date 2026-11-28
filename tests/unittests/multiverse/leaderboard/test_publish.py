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

"""Tests for sending a leaderboard submission, without the network."""

import base64
import hashlib
import http.client
import io
import json
import re
import subprocess
import sys
import types
import urllib.error
import urllib.request

import pytest

from multiverse.leaderboard import publish
from tests.unittests.multiverse.leaderboard import builders

REPOSITORY = publish.LEADERBOARD_REPOSITORY
FORK = "ana/multiverse-benchmark.github.io"
START = "a1" * 20
SCORE_PATH = f"submissions/v1.1.0/{builders.ENTRY_ID}.json"
PULL_URL = f"https://github.com/{REPOSITORY}/pull/7"
SCORE_FILE = (
    '{"format": "multiverse-leaderboard-submission", "é": 1}\n'.encode()
)
TITLE = "Leaderboard submission: Trial Model (bare, v1.1.0 validation)"
BRANCH = re.compile(rf"submission/{builders.ENTRY_ID}-\d{{8}}-\d{{6}}")
NOT_FOUND = (404, {"message": "Not Found"})


class FakeGitHub:
  """Answers the GitHub calls of `open_pull_request` and records them.

  `push` says whether the token can write to the leaderboard repository.
  `branch_failures` is how many times creating the branch fails before it
  succeeds. `refuse` maps a (method, path) to the answer to give instead.
  """

  def __init__(
      self,
      *,
      push=False,
      base="main",
      branch_failures=0,
      existing_sha=None,
      refuse=None,
  ):
    self.head = REPOSITORY if push else FORK
    self.calls = []
    self._push = push
    self._base = base
    self._branch_failures = branch_failures
    self._existing_sha = existing_sha
    self._refuse = refuse or {}

  def __call__(self, method, path, body=None):
    self.calls.append((method, path, body))
    if (method, path) in self._refuse:
      return self._refuse[(method, path)]
    if (method, path) == ("GET", "/user"):
      return 200, {"login": "ana"}
    if (method, path) == ("GET", f"/repos/{REPOSITORY}"):
      return 200, {
          "full_name": REPOSITORY,
          "default_branch": self._base,
          "permissions": {"pull": True, "push": self._push},
      }
    if (method, path) == ("POST", f"/repos/{REPOSITORY}/forks"):
      return 202, {"full_name": FORK}
    if (method, path) == (
        "GET",
        f"/repos/{REPOSITORY}/git/ref/heads/{self._base}",
    ):
      return 200, {"ref": f"refs/heads/{self._base}", "object": {"sha": START}}
    if (method, path) == ("POST", f"/repos/{self.head}/git/refs"):
      if len(self.bodies("POST", "/git/refs")) <= self._branch_failures:
        return 422, {"message": "Object does not exist"}
      return 201, {"ref": body["ref"]}
    if (method, path) == ("POST", f"/repos/{FORK}/merge-upstream"):
      return 200, {"merge_type": "fast-forward"}
    if method == "GET" and path.startswith(
        f"/repos/{self.head}/contents/{SCORE_PATH}?ref="
    ):
      if self._existing_sha:
        return 200, {"path": SCORE_PATH, "sha": self._existing_sha}
      return NOT_FOUND
    if (method, path) == ("PUT", f"/repos/{self.head}/contents/{SCORE_PATH}"):
      return 201, {"content": {"path": SCORE_PATH}}
    if (method, path) == ("POST", f"/repos/{REPOSITORY}/pulls"):
      return 201, {"html_url": PULL_URL, "number": 7}
    return NOT_FOUND

  def bodies(self, method, path_end):
    """Return the bodies of the recorded calls to paths with this ending."""
    return [
        body
        for called, path, body in self.calls
        if called == method and path.split("?")[0].endswith(path_end)
    ]

  def steps(self):
    """Return the calls as text, with the name of the branch left out."""
    return [
        f"{method} {BRANCH.sub('BRANCH', path)}"
        for method, path, _ in self.calls
    ]


def open_pull_request(document, github, **options):
  waits = []
  url = publish.open_pull_request(
      document,
      SCORE_FILE,
      REPOSITORY,
      "trial-token",
      call=github,
      wait=waits.append,
      **options,
  )
  return url, waits


# ---------------------------------------------------------------------------
# The pull request.
# ---------------------------------------------------------------------------


def test_with_push_permission_the_branch_is_in_the_repository_itself(valid):
  document, _ = valid
  github = FakeGitHub(push=True)

  url, waits = open_pull_request(document, github)

  assert url == PULL_URL
  assert waits == []
  assert github.steps() == [
      "GET /user",
      f"GET /repos/{REPOSITORY}",
      f"GET /repos/{REPOSITORY}/git/ref/heads/main",
      f"POST /repos/{REPOSITORY}/git/refs",
      f"GET /repos/{REPOSITORY}/contents/{SCORE_PATH}?ref=BRANCH",
      f"PUT /repos/{REPOSITORY}/contents/{SCORE_PATH}",
      f"POST /repos/{REPOSITORY}/pulls",
  ]
  (new_branch,) = github.bodies("POST", "/git/refs")
  branch = new_branch["ref"].removeprefix("refs/heads/")
  assert BRANCH.fullmatch(branch)
  assert new_branch == {"ref": f"refs/heads/{branch}", "sha": START}
  (commit,) = github.bodies("PUT", SCORE_PATH)
  assert commit == {
      "message": TITLE,
      "content": base64.b64encode(SCORE_FILE).decode(),
      "branch": branch,
  }
  (pull,) = github.bodies("POST", "/pulls")
  assert pull == {
      "title": TITLE,
      # In the repository itself the head is the name of the branch.
      "head": branch,
      "base": "main",
      "body": publish.pull_request_body(document),
      "maintainer_can_modify": True,
  }


def test_without_push_permission_the_pull_request_comes_from_a_fork(valid):
  document, _ = valid
  github = FakeGitHub(push=False)

  url, waits = open_pull_request(document, github)

  assert url == PULL_URL
  # The fork was ready at once: no wait, and no call to bring it up to date.
  assert waits == []
  assert github.steps() == [
      "GET /user",
      f"GET /repos/{REPOSITORY}",
      f"POST /repos/{REPOSITORY}/forks",
      # The start commit is read from the leaderboard, never from the fork.
      f"GET /repos/{REPOSITORY}/git/ref/heads/main",
      f"POST /repos/{FORK}/git/refs",
      f"GET /repos/{FORK}/contents/{SCORE_PATH}?ref=BRANCH",
      f"PUT /repos/{FORK}/contents/{SCORE_PATH}",
      f"POST /repos/{REPOSITORY}/pulls",
  ]
  assert github.bodies("POST", "/forks") == [{"default_branch_only": True}]
  (new_branch,) = github.bodies("POST", "/git/refs")
  branch = new_branch["ref"].removeprefix("refs/heads/")
  assert BRANCH.fullmatch(branch)
  assert new_branch["sha"] == START
  (commit,) = github.bodies("PUT", SCORE_PATH)
  assert base64.b64decode(commit["content"]) == SCORE_FILE
  assert commit["branch"] == branch
  assert "sha" not in commit
  (pull,) = github.bodies("POST", "/pulls")
  assert pull["head"] == f"ana:{branch}"
  assert pull["base"] == "main"
  assert pull["title"] == TITLE
  assert pull["body"] == publish.pull_request_body(document)


@pytest.mark.parametrize("failures", [1, 2])
def test_a_fork_that_is_ready_after_a_moment(valid, failures):
  document, _ = valid
  github = FakeGitHub(branch_failures=failures)

  url, waits = open_pull_request(document, github)

  assert url == PULL_URL
  assert waits == [2] * failures
  bodies = github.bodies("POST", "/git/refs")
  assert len(bodies) == failures + 1
  # Every attempt asks for the same branch at the same commit.
  assert all(body == bodies[0] for body in bodies)
  assert github.bodies("POST", "/merge-upstream") == []
  assert github.steps()[-3:] == [
      f"GET /repos/{FORK}/contents/{SCORE_PATH}?ref=BRANCH",
      f"PUT /repos/{FORK}/contents/{SCORE_PATH}",
      f"POST /repos/{REPOSITORY}/pulls",
  ]


@pytest.mark.parametrize("failures", [3, 4, 30])
def test_a_fork_that_stays_behind_is_brought_up_to_date_once(valid, failures):
  document, _ = valid
  github = FakeGitHub(branch_failures=failures)

  url, waits = open_pull_request(document, github)

  assert url == PULL_URL
  assert waits == [2] * failures
  assert len(github.bodies("POST", "/git/refs")) == failures + 1
  assert github.bodies("POST", "/merge-upstream") == [{"branch": "main"}]
  # After the branch could not be made three times, before the next attempt.
  create = f"POST /repos/{FORK}/git/refs"
  assert github.steps()[4:9] == [
      create,
      create,
      create,
      f"POST /repos/{FORK}/merge-upstream",
      create,
  ]


def test_a_fork_that_is_never_ready_ends_the_attempt(valid):
  document, _ = valid
  github = FakeGitHub(branch_failures=1000)
  waits = []

  with pytest.raises(publish.PublishError) as refused:
    publish.open_pull_request(
        document,
        SCORE_FILE,
        REPOSITORY,
        "trial-token",
        call=github,
        wait=waits.append,
    )

  # The error names the fork and says what to do about one that is stale.
  assert str(refused.value) == (
      f"The branch could not be created in your fork {FORK} (Object does not"
      f" exist). If the fork is out of date with {REPOSITORY}, delete it on"
      " GitHub and run the command again."
  )
  assert waits == [2] * 30
  assert len(github.bodies("POST", "/git/refs")) == 31
  assert len(github.bodies("POST", "/merge-upstream")) == 1
  # Nothing is committed and no pull request is opened.
  assert github.steps()[-1] == f"POST /repos/{FORK}/git/refs"
  assert github.bodies("PUT", SCORE_PATH) == []
  assert github.bodies("POST", "/pulls") == []


def test_with_push_permission_a_branch_that_cannot_be_made_raises_at_once(
    valid,
):
  document, _ = valid
  github = FakeGitHub(push=True, branch_failures=1)
  waits = []

  with pytest.raises(publish.PublishError, match="create the branch"):
    publish.open_pull_request(
        document,
        SCORE_FILE,
        REPOSITORY,
        "trial-token",
        call=github,
        wait=waits.append,
    )

  assert waits == []
  assert len(github.bodies("POST", "/git/refs")) == 1
  assert github.bodies("POST", "/merge-upstream") == []
  assert github.steps()[-1] == f"POST /repos/{REPOSITORY}/git/refs"


@pytest.mark.parametrize("push", [True, False])
def test_an_existing_score_file_is_replaced_by_its_sha(valid, push):
  document, _ = valid
  github = FakeGitHub(push=push, existing_sha="b2" * 20)

  url, _ = open_pull_request(document, github)

  assert url == PULL_URL
  (commit,) = github.bodies("PUT", SCORE_PATH)
  assert commit["sha"] == "b2" * 20
  assert base64.b64decode(commit["content"]) == SCORE_FILE
  # The file is looked up on the new branch, where it is committed.
  (lookup,) = [
      step
      for step in github.steps()
      if step.startswith("GET") and "contents" in step
  ]
  assert lookup == f"GET /repos/{github.head}/contents/{SCORE_PATH}?ref=BRANCH"


@pytest.mark.parametrize("push", [True, False])
def test_the_default_branch_of_the_leaderboard_is_the_base(valid, push):
  document, _ = valid
  github = FakeGitHub(push=push, base="trunk", branch_failures=0 if push else 3)

  open_pull_request(document, github)

  assert f"GET /repos/{REPOSITORY}/git/ref/heads/trunk" in github.steps()
  assert github.bodies("POST", "/pulls")[0]["base"] == "trunk"
  if not push:
    assert github.bodies("POST", "/merge-upstream") == [{"branch": "trunk"}]


@pytest.mark.parametrize(
    "push, method, path, answer, message",
    [
        (
            False,
            "GET",
            "/user",
            (401, {"message": "Bad credentials"}),
            "GitHub refused to accept the token: 401 Bad credentials",
        ),
        (
            False,
            "GET",
            f"/repos/{REPOSITORY}",
            NOT_FOUND,
            f"GitHub refused to read {REPOSITORY}: 404 Not Found",
        ),
        (
            False,
            "POST",
            f"/repos/{REPOSITORY}/forks",
            (
                403,
                {"message": "Resource not accessible by personal access token"},
            ),
            (
                f"GitHub refused to fork {REPOSITORY}: 403 Resource not"
                " accessible by personal access token"
            ),
        ),
        (
            False,
            "GET",
            f"/repos/{REPOSITORY}/git/ref/heads/main",
            (502, "Bad Gateway"),
            (
                f"GitHub refused to read the main branch of {REPOSITORY}: 502"
                " Bad Gateway"
            ),
        ),
        (
            False,
            "PUT",
            f"/repos/{FORK}/contents/{SCORE_PATH}",
            (409, {"message": "Conflict"}),
            f"GitHub refused to commit {SCORE_PATH}: 409 Conflict",
        ),
        (
            True,
            "PUT",
            f"/repos/{REPOSITORY}/contents/{SCORE_PATH}",
            (422, {"message": "Invalid request"}),
            f"GitHub refused to commit {SCORE_PATH}: 422 Invalid request",
        ),
        (
            False,
            "POST",
            f"/repos/{REPOSITORY}/pulls",
            (422, {"message": "Validation Failed"}),
            "GitHub refused to open the pull request: 422 Validation Failed",
        ),
        (
            True,
            "POST",
            f"/repos/{REPOSITORY}/pulls",
            (200, {"html_url": PULL_URL}),
            "GitHub refused to open the pull request: 200 None",
        ),
    ],
)
def test_a_refused_request_raises_and_ends_the_attempt(
    valid, push, method, path, answer, message
):
  document, _ = valid
  github = FakeGitHub(push=push, refuse={(method, path): answer})

  with pytest.raises(publish.PublishError) as refused:
    open_pull_request(document, github)

  assert str(refused.value) == message
  # The refused call is the last one.
  assert github.calls[-1][:2] == (method, path)


def test_the_token_reaches_github_when_no_call_is_given(valid, monkeypatch):
  document, _ = valid
  github = FakeGitHub(push=True)
  tokens = []

  def client(token):
    tokens.append(token)
    return github

  monkeypatch.setattr(publish, "_github", client)

  url = publish.open_pull_request(
      document, SCORE_FILE, REPOSITORY, "trial-token"
  )

  assert url == PULL_URL
  assert tokens == ["trial-token"]


def test_submission_path_is_the_place_of_a_score_file_in_the_leaderboard():
  assert publish.submission_path("v1.1.0", "trial_model-bare") == SCORE_PATH


# ---------------------------------------------------------------------------
# The description of the pull request.
# ---------------------------------------------------------------------------


def test_pull_request_body_names_the_model_and_gives_the_five_rates(valid):
  document, _ = valid
  document["summary"] = {
      "Average": {"passed": 301, "scored": 400},
      "ST": {"passed": 100, "scored": 100},
      "IF": {"passed": 51, "scored": 100},
      "MT": {"passed": 87, "scored": 100},
      "MTIF": {"passed": 63, "scored": 100},
  }
  document["run"]["code"]["commits"] = [builders.COMMIT, "2e" * 20]

  body = publish.pull_request_body(document)

  assert "| Model | Trial Model (Trial Lab, open) |" in body
  assert "| Harness | bare |" in body
  assert "| Submitter | Trial Lab |" in body
  assert "| Code | 1f1f1f1f1f1f, 2e2e2e2e2e2e |" in body
  assert f"| Trajectories | {builders.ARCHIVE_URL} |" in body
  assert "| Average | ST | IF | MT | MTIF |" in body
  assert "| 75.2 | 100.0 | 51.0 | 87.0 | 63.0 |" in body
  assert "the validation set of v1.1.0" in body
  assert body.endswith("\n")


def test_pull_request_body_rounds_the_rates_to_one_decimal(valid):
  document, _ = valid
  document["summary"] = {
      "Average": {"passed": 1, "scored": 3},
      "ST": {"passed": 2, "scored": 3},
      "IF": {"passed": 0, "scored": 7},
      "MT": {"passed": 7, "scored": 7},
      "MTIF": {"passed": 1, "scored": 8},
  }

  assert "| 33.3 | 66.7 | 0.0 | 100.0 | 12.5 |" in publish.pull_request_body(
      document
  )


def test_pull_request_body_lists_the_paths_that_differ_from_the_public_code(
    valid,
):
  document, _ = valid
  code = document["run"]["code"]

  code["changed_paths"] = []
  unchanged = publish.pull_request_body(document)
  assert "differ from the public code" not in unchanged
  assert "not determined" not in unchanged

  code["changed_paths"] = None
  assert "was not determined." in publish.pull_request_body(document)
  del code["changed_paths"]
  assert "was not determined." in publish.pull_request_body(document)

  code["changed_paths"] = [
      f"configs/model_{number}.yaml" for number in range(60)
  ]
  listed = publish.pull_request_body(document)
  assert "Paths that differ from the public code:" in listed
  assert "- `configs/model_0.yaml`" in listed
  assert "- `configs/model_49.yaml`" in listed
  assert "- `configs/model_50.yaml`" not in listed
  assert "not determined" not in listed


# ---------------------------------------------------------------------------
# The public address of the archive.
# ---------------------------------------------------------------------------


class Response(io.BytesIO):
  """What `urlopen` returns: a body to read, in a `with` block.

  With `breaks_off`, reading past the body raises it, as a connection that
  is lost before the end of the file does.
  """

  status = 200

  def __init__(self, body, breaks_off=None):
    super().__init__(body)
    self.taken = 0
    self._breaks_off = breaks_off

  def read(self, size=-1):
    data = super().read(size)
    if not data and self._breaks_off is not None:
      raise self._breaks_off
    self.taken += len(data)
    return data


class Served:
  """Stands in for `urlopen`: a test sets what it returns or raises."""

  def __init__(self):
    self.body = b""
    self.error = None
    self.breaks_off = None
    self.requests = []
    self.response = None

  def urlopen(self, request, timeout=None):
    self.requests.append((request, timeout))
    if self.error is not None:
      raise self.error
    self.response = Response(self.body, self.breaks_off)
    return self.response


@pytest.fixture
def served(monkeypatch):
  server = Served()
  monkeypatch.setattr(urllib.request, "urlopen", server.urlopen)
  return server


ARCHIVE = bytes(range(256)) * 40


def sha256(data):
  return hashlib.sha256(data).hexdigest()


def test_an_address_that_returns_the_archive_passes(served):
  served.body = ARCHIVE

  publish.verify_archive_url(
      builders.ARCHIVE_URL, sha256(ARCHIVE), len(ARCHIVE)
  )

  ((request, timeout),) = served.requests
  assert request.full_url == builders.ARCHIVE_URL
  assert request.get_method() == "GET"
  assert request.get_header("User-agent") == "multiverse-submit"
  # Without a credential: the address must be public.
  assert request.get_header("Authorization") is None
  assert timeout


def test_an_archive_larger_than_one_read_passes(served):
  served.body = ARCHIVE * 300  # More than the megabyte read at a time.
  assert len(served.body) > 2 * (1 << 20)

  publish.verify_archive_url(
      builders.ARCHIVE_URL, sha256(served.body), len(served.body)
  )


def test_an_address_that_returns_other_bytes_raises(served):
  served.body = ARCHIVE[:-1] + b"\x00"
  assert len(served.body) == len(ARCHIVE)

  with pytest.raises(
      publish.PublishError, match="is not the trajectory archive"
  ):
    publish.verify_archive_url(
        builders.ARCHIVE_URL, sha256(ARCHIVE), len(ARCHIVE)
    )


@pytest.mark.parametrize(
    "body",
    [ARCHIVE[:-1], ARCHIVE + b"\x00", b"", b"<html>Sign in to continue</html>"],
)
def test_an_address_that_returns_another_size_raises(served, body):
  served.body = body

  with pytest.raises(publish.PublishError, match="its size or sha256 differs"):
    publish.verify_archive_url(
        builders.ARCHIVE_URL, sha256(ARCHIVE), len(ARCHIVE)
    )


def test_the_size_is_checked_even_when_the_hash_was_computed_from_the_file(
    served,
):
  served.body = ARCHIVE

  with pytest.raises(publish.PublishError, match="its size or sha256 differs"):
    publish.verify_archive_url(
        builders.ARCHIVE_URL, sha256(ARCHIVE), len(ARCHIVE) + 1
    )


def test_a_file_much_larger_than_the_archive_is_not_read_to_its_end(served):
  served.body = b"x" * (5 << 20)

  with pytest.raises(
      publish.PublishError, match="is not the trajectory archive"
  ):
    publish.verify_archive_url(builders.ARCHIVE_URL, sha256(ARCHIVE), 100)

  assert served.response.taken <= 1 << 20


@pytest.mark.parametrize(
    "error",
    [
        urllib.error.HTTPError(
            builders.ARCHIVE_URL, 404, "Not Found", None, io.BytesIO(b"")
        ),
        urllib.error.HTTPError(
            builders.ARCHIVE_URL, 401, "Unauthorized", None, io.BytesIO(b"")
        ),
        urllib.error.URLError("Name or service not known"),
        TimeoutError("timed out"),
        ConnectionResetError("reset by peer"),
    ],
)
def test_an_address_that_cannot_be_downloaded_raises(served, error):
  served.error = error

  with pytest.raises(publish.PublishError) as refused:
    publish.verify_archive_url(
        builders.ARCHIVE_URL, sha256(ARCHIVE), len(ARCHIVE)
    )

  assert f"cannot be downloaded from {builders.ARCHIVE_URL}" in str(
      refused.value
  )
  assert "must be public" in str(refused.value)


def test_a_download_that_breaks_off_raises_a_publish_error(served):
  served.body = ARCHIVE[:1000]
  served.breaks_off = http.client.IncompleteRead(b"", len(ARCHIVE) - 1000)

  with pytest.raises(publish.PublishError, match="cannot be downloaded"):
    publish.verify_archive_url(
        builders.ARCHIVE_URL, sha256(ARCHIVE), len(ARCHIVE)
    )


@pytest.mark.parametrize(
    "text",
    [
        "trajectories.tar.gz",
        "huggingface.co/datasets/trial-lab/trajectories/a.tar.gz",
        "",
    ],
)
def test_text_that_is_not_an_address_raises_a_publish_error(served, text):
  with pytest.raises(publish.PublishError, match="cannot be downloaded"):
    publish.verify_archive_url(text, sha256(ARCHIVE), len(ARCHIVE))

  assert served.requests == []


# ---------------------------------------------------------------------------
# The upload of the archive.
# ---------------------------------------------------------------------------


@pytest.fixture
def hub(monkeypatch):
  """Stand in for `huggingface_hub`; the test reads what was asked of it."""

  class Hub:
    calls = []
    error = None
    oid = "c3" * 20

  class HfApi:

    def create_repo(self, repository, **options):
      Hub.calls.append(("create_repo", repository, options))

    def upload_file(self, **options):
      Hub.calls.append(("upload_file", options))
      if Hub.error is not None:
        raise Hub.error
      return types.SimpleNamespace(oid=Hub.oid)

  Hub.calls = []
  module = types.ModuleType("huggingface_hub")
  module.HfApi = HfApi
  monkeypatch.setitem(sys.modules, "huggingface_hub", module)
  return Hub


def test_upload_archive_returns_an_address_that_names_the_commit(hub, tmp_path):
  path = str(tmp_path / "trial_model-bare.trajectories.tar.gz")

  url = publish.upload_archive(
      path, "trial-lab/trajectories", "trial_model-bare"
  )

  assert url == (
      "https://huggingface.co/datasets/trial-lab/trajectories/resolve/"
      f"{'c3' * 20}/trial_model-bare/trajectories.tar.gz"
  )
  assert hub.calls == [
      (
          "create_repo",
          "trial-lab/trajectories",
          {"repo_type": "dataset", "exist_ok": True},
      ),
      (
          "upload_file",
          {
              "path_or_fileobj": path,
              "path_in_repo": "trial_model-bare/trajectories.tar.gz",
              "repo_id": "trial-lab/trajectories",
              "repo_type": "dataset",
              "commit_message": "MultiVerse trajectories of trial_model-bare",
          },
      ),
  ]


def test_upload_archive_without_a_commit_id_names_the_main_branch(
    hub, tmp_path
):
  hub.oid = None

  url = publish.upload_archive(
      str(tmp_path / "a.tar.gz"), "trial-lab/trajectories", "trial_model-bare"
  )

  assert "/resolve/main/trial_model-bare/trajectories.tar.gz" in url


def test_a_failed_upload_raises_a_publish_error(hub, tmp_path):
  hub.error = PermissionError("403 Forbidden: no write access\nRequest ID: 1")

  with pytest.raises(publish.PublishError) as refused:
    publish.upload_archive(
        str(tmp_path / "a.tar.gz"), "trial-lab/trajectories", "trial_model-bare"
    )

  message = str(refused.value)
  assert (
      "The upload to the Hub repository trial-lab/trajectories failed"
      in message
  )
  assert "PermissionError: 403 Forbidden: no write access." in message
  assert "Request ID" not in message
  assert "--trajectories_url" in message


# ---------------------------------------------------------------------------
# The GitHub token and the GitHub client.
# ---------------------------------------------------------------------------


def no_cli(*arguments, **options):
  raise FileNotFoundError("gh")


def test_github_token_comes_from_the_environment_first(monkeypatch):
  monkeypatch.setattr(subprocess, "run", no_cli)
  monkeypatch.setenv("GITHUB_TOKEN", "from-github-token")
  monkeypatch.setenv("GH_TOKEN", "from-gh-token")
  assert publish.github_token() == "from-github-token"

  monkeypatch.delenv("GITHUB_TOKEN")
  assert publish.github_token() == "from-gh-token"

  monkeypatch.setenv("GITHUB_TOKEN", "")
  assert publish.github_token() == "from-gh-token"


def test_github_token_comes_from_the_github_cli_otherwise(monkeypatch):
  monkeypatch.delenv("GITHUB_TOKEN", raising=False)
  monkeypatch.delenv("GH_TOKEN", raising=False)
  commands = []

  def run(command, **options):
    commands.append(command)
    return subprocess.CompletedProcess(command, 0, stdout="from-the-cli\n")

  monkeypatch.setattr(subprocess, "run", run)

  assert publish.github_token() == "from-the-cli"
  assert commands == [["gh", "auth", "token"]]


def test_without_a_token_anywhere_github_token_is_none(monkeypatch):
  monkeypatch.delenv("GITHUB_TOKEN", raising=False)
  monkeypatch.delenv("GH_TOKEN", raising=False)

  monkeypatch.setattr(subprocess, "run", no_cli)
  assert publish.github_token() is None

  def not_logged_in(command, **options):
    raise subprocess.CalledProcessError(1, command)

  monkeypatch.setattr(subprocess, "run", not_logged_in)
  assert publish.github_token() is None

  monkeypatch.setattr(
      subprocess,
      "run",
      lambda command, **options: subprocess.CompletedProcess(
          command, 0, stdout="\n"
      ),
  )
  assert publish.github_token() is None


def test_the_github_client_sends_the_token_and_reads_json(served):
  served.body = b'{"login": "ana"}'
  call = publish._github("trial-token")

  assert call("GET", "/user") == (200, {"login": "ana"})

  ((request, timeout),) = served.requests
  assert request.full_url == "https://api.github.com/user"
  assert request.get_method() == "GET"
  assert request.data is None
  assert request.get_header("Authorization") == "Bearer trial-token"
  assert request.get_header("Accept") == "application/vnd.github+json"
  assert request.get_header("User-agent") == "multiverse-submit"
  assert timeout


def test_the_github_client_sends_a_body_as_json(served):
  served.body = b""
  call = publish._github("trial-token")

  result = call("POST", f"/repos/{FORK}/merge-upstream", {"branch": "main"})

  assert result == (200, None)
  ((request, _),) = served.requests
  assert request.get_method() == "POST"
  assert (
      request.full_url == f"https://api.github.com/repos/{FORK}/merge-upstream"
  )
  assert json.loads(request.data) == {"branch": "main"}


@pytest.mark.parametrize(
    "body, expected",
    [
        (b'{"message": "Not Found"}', {"message": "Not Found"}),
        (b"<html>Bad Gateway</html>", {"message": "<html>Bad Gateway</html>"}),
        (b"x" * 500, {"message": "x" * 200}),
    ],
)
def test_the_github_client_returns_a_refusal_as_status_and_body(
    served, body, expected
):
  served.error = urllib.error.HTTPError(
      "https://api.github.com/user", 404, "Not Found", None, io.BytesIO(body)
  )

  assert publish._github("trial-token")("GET", "/user") == (404, expected)


@pytest.mark.parametrize(
    "error",
    [urllib.error.URLError("Name or service not known"), TimeoutError("slow")],
)
def test_the_github_client_raises_when_github_cannot_be_reached(served, error):
  served.error = error

  with pytest.raises(publish.PublishError, match="GitHub cannot be reached"):
    publish._github("trial-token")("GET", "/user")


def test_a_token_the_fork_refuses_is_not_retried(valid):
  document, _ = valid
  refs = ("POST", f"/repos/{FORK}/git/refs")
  github = FakeGitHub(
      refuse={refs: (403, {"message": "Resource not accessible"})}
  )
  waits = []

  with pytest.raises(publish.PublishError) as refused:
    publish.open_pull_request(
        document,
        SCORE_FILE,
        REPOSITORY,
        "trial-token",
        call=github,
        wait=waits.append,
    )

  assert re.fullmatch(
      rf"GitHub refused to create the branch {BRANCH.pattern} in"
      rf" {re.escape(FORK)}: 403 Resource not accessible",
      str(refused.value),
  )
  assert waits == []
  assert len(github.bodies("POST", "/git/refs")) == 1
  assert github.bodies("POST", "/merge-upstream") == []


def test_the_pull_request_names_the_tasks_that_were_run_again(valid):
  document, _ = valid
  first, second = sorted(document["tasks"])[:2]
  document["tasks"][first]["attempts"] = {"scored": 2, "skipped": 0}
  document["tasks"][second]["attempts"] = {"scored": 1, "skipped": 3}

  body = publish.pull_request_body(document)

  assert "| Tasks run again after a scored result | 1 |" in body
  assert "| Tasks retried after an infrastructure failure | 1 |" in body
  assert "| Limit on one model request | 240 s |" in body
