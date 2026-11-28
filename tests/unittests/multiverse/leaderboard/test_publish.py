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
import io
import json
import re
import subprocess
import urllib.error
import urllib.request

import pytest

from multiverse.leaderboard import publish
from multiverse.leaderboard import submission_format as fmt
from tests.unittests.multiverse.leaderboard import builders

REPOSITORY = publish.LEADERBOARD_REPOSITORY
FORK = "ana/multiverse-benchmark.github.io"
START = "a1" * 20
START_TREE = "a2" * 20
TREE = "b1" * 20
COMMIT = "c1" * 20
SCORE_PATH = f"submissions/v1.1.0/{builders.ENTRY_ID}.json"
ARCHIVE_PATH = f"submissions/v1.1.0/{builders.ENTRY_ID}.trajectories.tar.gz"
PULL_URL = f"https://github.com/{REPOSITORY}/pull/7"
SCORE_FILE = (
    '{"format": "multiverse-leaderboard-submission", "é": 1}\n'.encode()
)
# What stands in for the trajectory archive: the sender does not open it.
ARCHIVE = bytes(range(256)) * 40
TITLE = "Leaderboard submission: Trial Model (bare, v1.1.0 validation)"
BRANCH = re.compile(rf"submission/{builders.ENTRY_ID}-\d{{8}}-\d{{6}}")
NOT_FOUND = (404, {"message": "Not Found"})
# The four steps that write to the repository the branch is made in.
STEPS = ("/git/blobs", "/git/trees", "/git/commits", "/git/refs")


def blob_sha(data):
  """Return the name the fake GitHub gives a stored file."""
  return hashlib.sha1(data).hexdigest()


class FakeGitHub:
  """Answers the GitHub calls of `open_pull_request` and records them.

  `push` says whether the token can write to the leaderboard repository.
  `failures` maps the ending of a step's path (one of `STEPS`) to how many
  times the step fails before it succeeds. `refuse` maps a (method, path) to
  the answer to give instead. `archive_answer` is the answer to the request
  that stores the archive.
  """

  def __init__(
      self,
      *,
      push=False,
      base="main",
      failures=None,
      refuse=None,
      archive_answer=None,
  ):
    self.head = REPOSITORY if push else FORK
    self.calls = []
    self.options = []
    self._push = push
    self._base = base
    self._failures = failures or {}
    self._refuse = refuse or {}
    self._archive_answer = archive_answer

  def __call__(self, method, path, body=None, **options):
    self.calls.append((method, path, body))
    self.options.append(options)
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
    if (method, path) == ("GET", f"/repos/{REPOSITORY}/git/commits/{START}"):
      return 200, {"sha": START, "tree": {"sha": START_TREE}}
    if (method, path) == ("POST", f"/repos/{FORK}/merge-upstream"):
      return 200, {"merge_type": "fast-forward"}
    for step in STEPS:
      if (method, path) == ("POST", f"/repos/{self.head}{step}"):
        if len(self.bodies("POST", step)) <= self._failures.get(step, 0):
          return 422, {"message": "Object does not exist"}
        if step == "/git/blobs":
          assert body["encoding"] == "base64"
          data = base64.b64decode(body["content"])
          if data == ARCHIVE and self._archive_answer is not None:
            return self._archive_answer
          return 201, {"sha": blob_sha(data)}
        if step == "/git/trees":
          return 201, {"sha": TREE}
        if step == "/git/commits":
          return 201, {"sha": COMMIT}
        return 201, {"ref": body["ref"]}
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
    """Return the calls as text."""
    return [f"{method} {path}" for method, path, _ in self.calls]

  def stored(self):
    """Return the files that were stored, in the order they were sent."""
    return [
        base64.b64decode(body["content"])
        for body in self.bodies("POST", "/git/blobs")
    ]


@pytest.fixture
def submission(valid, tmp_path):
  """A score file and, beside it, the archive that it names."""
  document, _ = valid
  path = tmp_path / (builders.ENTRY_ID + fmt.ARCHIVE_SUFFIX)
  path.write_bytes(ARCHIVE)
  document["trajectories"] = {
      "sha256": hashlib.sha256(ARCHIVE).hexdigest(),
      "bytes": len(ARCHIVE),
  }
  return document, str(path)


def open_pull_request(submission, github):
  document, archive = submission
  waits = []
  url = publish.open_pull_request(
      document,
      SCORE_FILE,
      archive,
      REPOSITORY,
      "trial-token",
      call=github,
      wait=waits.append,
  )
  return url, waits


def refused_pull_request(submission, github):
  """Return the error of an attempt that must fail, and its waits."""
  document, archive = submission
  waits = []
  with pytest.raises(publish.PublishError) as refused:
    publish.open_pull_request(
        document,
        SCORE_FILE,
        archive,
        REPOSITORY,
        "trial-token",
        call=github,
        wait=waits.append,
    )
  return str(refused.value), waits


# ---------------------------------------------------------------------------
# The pull request.
# ---------------------------------------------------------------------------


def test_with_push_permission_the_branch_is_in_the_repository_itself(
    submission,
):
  document, _ = submission
  github = FakeGitHub(push=True)

  url, waits = open_pull_request(submission, github)

  assert url == PULL_URL
  assert waits == []
  assert github.steps() == [
      "GET /user",
      f"GET /repos/{REPOSITORY}",
      f"GET /repos/{REPOSITORY}/git/ref/heads/main",
      f"GET /repos/{REPOSITORY}/git/commits/{START}",
      f"POST /repos/{REPOSITORY}/git/blobs",
      f"POST /repos/{REPOSITORY}/git/blobs",
      f"POST /repos/{REPOSITORY}/git/trees",
      f"POST /repos/{REPOSITORY}/git/commits",
      f"POST /repos/{REPOSITORY}/git/refs",
      f"POST /repos/{REPOSITORY}/pulls",
  ]
  # The score file is stored first, then the archive.
  assert github.stored() == [SCORE_FILE, ARCHIVE]
  # One commit on the leaderboard's newest commit holds both files.
  (tree,) = github.bodies("POST", "/git/trees")
  assert tree == {
      "base_tree": START_TREE,
      "tree": [
          {
              "path": SCORE_PATH,
              "mode": "100644",
              "type": "blob",
              "sha": blob_sha(SCORE_FILE),
          },
          {
              "path": ARCHIVE_PATH,
              "mode": "100644",
              "type": "blob",
              "sha": blob_sha(ARCHIVE),
          },
      ],
  }
  (commit,) = github.bodies("POST", "/git/commits")
  assert commit == {"message": TITLE, "tree": TREE, "parents": [START]}
  (new_branch,) = github.bodies("POST", "/git/refs")
  branch = new_branch["ref"].removeprefix("refs/heads/")
  assert BRANCH.fullmatch(branch)
  assert new_branch == {"ref": f"refs/heads/{branch}", "sha": COMMIT}
  (pull,) = github.bodies("POST", "/pulls")
  assert pull == {
      "title": TITLE,
      # In the repository itself the head is the name of the branch.
      "head": branch,
      "base": "main",
      "body": publish.pull_request_body(document),
      "maintainer_can_modify": True,
  }


def test_without_push_permission_the_pull_request_comes_from_a_fork(
    submission,
):
  document, _ = submission
  github = FakeGitHub(push=False)

  url, waits = open_pull_request(submission, github)

  assert url == PULL_URL
  # The fork was ready at once: no wait, and no call to bring it up to date.
  assert waits == []
  assert github.steps() == [
      "GET /user",
      f"GET /repos/{REPOSITORY}",
      f"POST /repos/{REPOSITORY}/forks",
      # The start commit is read from the leaderboard, never from the fork.
      f"GET /repos/{REPOSITORY}/git/ref/heads/main",
      f"GET /repos/{REPOSITORY}/git/commits/{START}",
      f"POST /repos/{FORK}/git/blobs",
      f"POST /repos/{FORK}/git/blobs",
      f"POST /repos/{FORK}/git/trees",
      f"POST /repos/{FORK}/git/commits",
      f"POST /repos/{FORK}/git/refs",
      f"POST /repos/{REPOSITORY}/pulls",
  ]
  assert github.bodies("POST", "/forks") == [{"default_branch_only": True}]
  assert github.stored() == [SCORE_FILE, ARCHIVE]
  assert github.bodies("POST", "/git/commits")[0]["parents"] == [START]
  (new_branch,) = github.bodies("POST", "/git/refs")
  branch = new_branch["ref"].removeprefix("refs/heads/")
  assert BRANCH.fullmatch(branch)
  assert new_branch["sha"] == COMMIT
  (pull,) = github.bodies("POST", "/pulls")
  assert pull["head"] == f"ana:{branch}"
  assert pull["base"] == "main"
  assert pull["title"] == TITLE
  assert pull["body"] == publish.pull_request_body(document)


def test_the_archive_is_sent_once_with_a_long_time_to_answer(submission):
  github = FakeGitHub()

  open_pull_request(submission, github)

  sent = [
      options
      for (_, path, _), options in zip(github.calls, github.options)
      if path.endswith("/git/blobs")
  ]
  # Only the request that carries the archive is given more time.
  assert sent == [{}, {"timeout": publish._ARCHIVE_TIMEOUT}]
  assert publish._ARCHIVE_TIMEOUT > publish._TIMEOUT
  assert all(
      options == {}
      for (_, path, _), options in zip(github.calls, github.options)
      if not path.endswith("/git/blobs")
  )


def test_an_entry_that_is_corrected_is_sent_like_a_new_one(submission):
  # The commit names both paths on the leaderboard's newest tree: a file
  # that is there already is replaced, and none has to be read first.
  github = FakeGitHub()

  url, _ = open_pull_request(submission, github)

  assert url == PULL_URL
  assert not any("/contents/" in step for step in github.steps())
  assert [method for method, _, _ in github.calls].count("PUT") == 0
  (tree,) = github.bodies("POST", "/git/trees")
  assert tree["base_tree"] == START_TREE
  assert [item["path"] for item in tree["tree"]] == [SCORE_PATH, ARCHIVE_PATH]


@pytest.mark.parametrize("failures", [1, 2])
def test_a_fork_that_is_ready_after_a_moment(submission, failures):
  github = FakeGitHub(failures={"/git/blobs": failures})

  url, waits = open_pull_request(submission, github)

  assert url == PULL_URL
  assert waits == [2] * failures
  # The small score file is tried until the fork takes it; the archive is
  # sent once, after that.
  assert github.stored() == [SCORE_FILE] * (failures + 1) + [ARCHIVE]
  assert github.bodies("POST", "/merge-upstream") == []
  assert github.steps()[-4:] == [
      f"POST /repos/{FORK}/git/trees",
      f"POST /repos/{FORK}/git/commits",
      f"POST /repos/{FORK}/git/refs",
      f"POST /repos/{REPOSITORY}/pulls",
  ]


@pytest.mark.parametrize("step", ["/git/trees", "/git/commits", "/git/refs"])
@pytest.mark.parametrize("failures", [3, 4, 30])
def test_a_fork_that_stays_behind_is_brought_up_to_date_once(
    submission, step, failures
):
  github = FakeGitHub(failures={step: failures})

  url, waits = open_pull_request(submission, github)

  assert url == PULL_URL
  assert waits == [2] * failures
  bodies = github.bodies("POST", step)
  assert len(bodies) == failures + 1
  # Every attempt asks for the same thing.
  assert all(body == bodies[0] for body in bodies)
  assert github.bodies("POST", "/merge-upstream") == [{"branch": "main"}]
  # After the step failed three times, before the next attempt.
  attempt = f"POST /repos/{FORK}{step}"
  first = github.steps().index(attempt)
  assert github.steps()[first : first + 5] == [
      attempt,
      attempt,
      attempt,
      f"POST /repos/{FORK}/merge-upstream",
      attempt,
  ]
  # The files were stored once each.
  assert github.stored() == [SCORE_FILE, ARCHIVE]


def test_a_fork_that_is_never_ready_ends_the_attempt(submission):
  github = FakeGitHub(failures={"/git/trees": 1000})

  message, waits = refused_pull_request(submission, github)

  # The error names the fork and says what to do about one that is stale.
  assert message == (
      "GitHub could not add the two files to the leaderboard's newest commit"
      f" in your fork {FORK} (Object does not exist). If the fork is out of"
      f" date with {REPOSITORY}, delete it on GitHub and run the command"
      " again."
  )
  assert waits == [2] * 30
  assert len(github.bodies("POST", "/git/trees")) == 31
  assert len(github.bodies("POST", "/merge-upstream")) == 1
  # Nothing is committed and no pull request is opened.
  assert github.steps()[-1] == f"POST /repos/{FORK}/git/trees"
  assert github.bodies("POST", "/git/commits") == []
  assert github.bodies("POST", "/git/refs") == []
  assert github.bodies("POST", "/pulls") == []


@pytest.mark.parametrize(
    "step, what",
    [
        ("/git/blobs", "store the score file"),
        ("/git/trees", "add the two files to the leaderboard's newest commit"),
        ("/git/commits", "commit the submission"),
        ("/git/refs", "create the branch"),
    ],
)
def test_with_push_permission_a_step_that_fails_raises_at_once(
    submission, step, what
):
  github = FakeGitHub(push=True, failures={step: 1})

  message, waits = refused_pull_request(submission, github)

  assert message.startswith(f"GitHub refused to {what}")
  assert message.endswith(f" in {REPOSITORY}: 422 Object does not exist")
  assert waits == []
  assert len(github.bodies("POST", step)) == 1
  assert github.bodies("POST", "/merge-upstream") == []
  assert github.steps()[-1] == f"POST /repos/{REPOSITORY}{step}"


@pytest.mark.parametrize("step", STEPS)
def test_a_token_the_fork_refuses_is_not_retried(submission, step):
  github = FakeGitHub(
      refuse={
          ("POST", f"/repos/{FORK}{step}"): (
              403,
              {"message": "Resource not accessible"},
          )
      }
  )

  message, waits = refused_pull_request(submission, github)

  assert message.startswith("GitHub refused to ")
  assert message.endswith(f" in {FORK}: 403 Resource not accessible")
  assert waits == []
  assert len(github.bodies("POST", step)) == 1
  assert github.bodies("POST", "/merge-upstream") == []
  assert github.bodies("POST", "/pulls") == []


def test_an_archive_the_fork_does_not_take_is_not_sent_again(submission):
  # The fork took the score file, so it is ready: the archive is not sent a
  # second time.
  github = FakeGitHub(archive_answer=(502, "Bad Gateway"))

  message, waits = refused_pull_request(submission, github)

  assert message == (
      f"GitHub refused to store the trajectory archive in {FORK}: 502 Bad"
      " Gateway"
  )
  assert waits == []
  assert github.stored() == [SCORE_FILE, ARCHIVE]
  assert github.bodies("POST", "/git/trees") == []


@pytest.mark.parametrize("push", [True, False])
def test_the_default_branch_of_the_leaderboard_is_the_base(submission, push):
  failures = {} if push else {"/git/trees": 3}
  github = FakeGitHub(push=push, base="trunk", failures=failures)

  open_pull_request(submission, github)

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
            "GET",
            f"/repos/{REPOSITORY}/git/commits/{START}",
            NOT_FOUND,
            (
                f"GitHub refused to read the newest commit of {REPOSITORY}: 404"
                " Not Found"
            ),
        ),
        (
            True,
            "POST",
            f"/repos/{REPOSITORY}/git/trees",
            (422, {"message": "Invalid request"}),
            (
                "GitHub refused to add the two files to the leaderboard's"
                f" newest commit in {REPOSITORY}: 422 Invalid request"
            ),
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
    submission, push, method, path, answer, message
):
  github = FakeGitHub(push=push, refuse={(method, path): answer})

  refused, _ = refused_pull_request(submission, github)

  assert refused == message
  # The refused call is the last one.
  assert github.calls[-1][:2] == (method, path)


def test_the_token_reaches_github_when_no_call_is_given(
    submission, monkeypatch
):
  document, archive = submission
  github = FakeGitHub(push=True)
  tokens = []

  def client(token):
    tokens.append(token)
    return github

  monkeypatch.setattr(publish, "_github", client)

  url = publish.open_pull_request(
      document, SCORE_FILE, archive, REPOSITORY, "trial-token"
  )

  assert url == PULL_URL
  assert tokens == ["trial-token"]


# ---------------------------------------------------------------------------
# The archive that is sent.
# ---------------------------------------------------------------------------


def test_an_archive_over_the_limit_is_refused_before_any_request(
    submission, monkeypatch
):
  monkeypatch.setattr(fmt, "MAX_ARCHIVE_BYTES", len(ARCHIVE) - 1)
  github = FakeGitHub()

  message, _ = refused_pull_request(submission, github)

  assert message == (
      "The trajectory archive is 0.0 MB; the leaderboard repository takes an"
      " archive of at most 0.0 MB."
  )
  assert github.calls == []


def test_an_archive_at_the_limit_is_sent(submission, monkeypatch):
  monkeypatch.setattr(fmt, "MAX_ARCHIVE_BYTES", len(ARCHIVE))

  url, _ = open_pull_request(submission, FakeGitHub())

  assert url == PULL_URL


@pytest.mark.parametrize(
    "change",
    [
        lambda named: named.update(sha256="0" * 64),
        lambda named: named.update(bytes=named["bytes"] + 1),
    ],
)
def test_a_file_that_the_score_file_does_not_name_is_not_sent(
    submission, change
):
  document, archive = submission
  change(document["trajectories"])
  github = FakeGitHub()

  message, _ = refused_pull_request(submission, github)

  assert message == (
      f"{archive} is not the trajectory archive that the score file names (its"
      " size or sha256 differs). Run `multiverse submit` again; it writes"
      " both files."
  )
  assert github.calls == []


def test_an_archive_that_is_not_there_is_reported(submission, tmp_path):
  document, _ = submission
  github = FakeGitHub()

  message, _ = refused_pull_request(
      (document, str(tmp_path / "missing.tar.gz")), github
  )

  assert message.startswith(
      f"The trajectory archive {tmp_path / 'missing.tar.gz'} cannot be read:"
  )
  assert github.calls == []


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
  assert "| Average | ST | IF | MT | MTIF |" in body
  assert "| 75.2 | 100.0 | 51.0 | 87.0 | 63.0 |" in body
  assert "the validation set of v1.1.0" in body
  assert body.endswith("\n")


def test_pull_request_body_names_the_two_files_of_the_submission(valid):
  document, _ = valid
  document["trajectories"] = {"sha256": "5e" * 32, "bytes": 14467310}

  body = publish.pull_request_body(document)

  assert f"| Score file | `{SCORE_PATH}` |" in body
  assert (
      f"| Trajectory archive | `{ARCHIVE_PATH}`, 13.8 MB, sha256"
      f" `{'5e' * 32}` |"
  ) in body
  # No address: the archive is a file of the pull request.
  assert "http" not in body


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


def test_the_pull_request_names_the_tasks_that_were_run_again(valid):
  document, _ = valid
  first, second = sorted(document["tasks"])[:2]
  document["tasks"][first]["attempts"] = {"scored": 2, "skipped": 0}
  document["tasks"][second]["attempts"] = {"scored": 1, "skipped": 3}

  body = publish.pull_request_body(document)

  assert "| Tasks run again after a scored result | 1 |" in body
  assert "| Tasks retried after an infrastructure failure | 1 |" in body
  assert "| Limit on one model request | 240 s |" in body


# ---------------------------------------------------------------------------
# The GitHub token and the GitHub client.
# ---------------------------------------------------------------------------


class Response(io.BytesIO):
  """What `urlopen` returns: a body to read, in a `with` block."""

  status = 200


class Served:
  """Stands in for `urlopen`: a test sets what it returns or raises."""

  def __init__(self):
    self.body = b""
    self.error = None
    self.requests = []

  def urlopen(self, request, timeout=None):
    self.requests.append((request, timeout))
    if self.error is not None:
      raise self.error
    return Response(self.body)


@pytest.fixture
def served(monkeypatch):
  server = Served()
  monkeypatch.setattr(urllib.request, "urlopen", server.urlopen)
  return server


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
  assert timeout == publish._TIMEOUT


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
  assert request.get_header("Content-type") == "application/json"
  assert json.loads(request.data) == {"branch": "main"}


def test_the_github_client_waits_longer_when_asked_to(served):
  served.body = b'{"sha": "d4"}'
  call = publish._github("trial-token")
  body = {"content": base64.b64encode(ARCHIVE).decode(), "encoding": "base64"}

  result = call("POST", f"/repos/{FORK}/git/blobs", body, timeout=900)

  assert result == (200, {"sha": "d4"})
  ((request, timeout),) = served.requests
  assert timeout == 900
  assert base64.b64decode(json.loads(request.data)["content"]) == ARCHIVE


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
