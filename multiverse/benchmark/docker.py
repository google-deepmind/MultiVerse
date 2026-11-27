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

"""Docker CLI wrapper with mandatory timeouts.

Routing Docker control commands through run_docker bounds how long a stalled
daemon can block a worker thread, including health checks and teardown.

Long-lived processes (the eval container's `docker run`, `docker logs -f`
followers) are intentionally NOT covered: they use Popen with their own
lifecycle management.
"""

import subprocess
from typing import List
from typing import Optional

# Backstop against a wedged daemon, not a tight SLA: control-plane ops (rm,
# inspect, ps) finish in seconds, but `docker rm -f` of a busy container or a
# first-use image pull can legitimately run minutes on a loaded host. 300s
# gives that headroom while still bounding a truly-hung daemon. Per-call
# overrides apply where a specific bound is known (e.g. harness `run -d`).
DEFAULT_TIMEOUT_SECONDS = 300


def docker_inspect_proves_absent(
    result: subprocess.CompletedProcess, *, resource_type: str
) -> bool:
  """Distinguish a missing Docker object from a daemon/transport failure."""
  if result.returncode == 0:
    return False
  diagnostic = getattr(result, "stderr", "") or getattr(result, "stdout", "")
  if isinstance(diagnostic, bytes):
    diagnostic = diagnostic.decode("utf-8", "replace")
  normalized = diagnostic.lower()
  if "no such object" in normalized:
    return True
  if resource_type == "container":
    return "no such container" in normalized
  if resource_type == "volume":
    return "no such volume" in normalized
  if resource_type == "network":
    return "no such network" in normalized or (
        "network" in normalized and "not found" in normalized
    )
  return False


# Docker-daemon mutation-serialization contention, not resource exhaustion:
# two concurrent `docker network create`/`docker run` calls raced on the
# daemon's internal object store. Distinct from an actual capacity/resource
# problem so callers can treat these as retryable contention evidence rather
# than an unclassified error they must ignore. Exact, lowercased substrings
# only -- never classify from arbitrary exception prose.
_KEY_CONFLICT_SIGNAL = "key modified"
_OPERATION_IN_PROGRESS_SIGNAL = "already in progress"


def _is_docker_invocation(cmd: object) -> bool:
  if isinstance(cmd, (list, tuple)):
    return bool(cmd) and cmd[0] == "docker"
  if isinstance(cmd, str):
    return cmd.split(maxsplit=1)[:1] == ["docker"]
  return False


def classify_docker_mutation_contention(exc: BaseException) -> Optional[str]:
  """Walk `exc`'s cause/context chain for a `CalledProcessError` whose `cmd`
  proves a real `docker ...` invocation, and classify its stderr against the
  two known Docker-daemon mutation-serialization contention signals.

  Returns `"docker_key_conflict"`, `"docker_operation_in_progress"`, or
  `None` if nothing in the chain matches. Never classifies from exception
  prose alone -- only a typed `CalledProcessError` whose `cmd` is verified
  to actually be a docker invocation, so an unrelated subprocess failure
  that happens to mention these words in unrelated output is not
  misclassified as Docker daemon contention.
  """
  seen: set[int] = set()
  current: Optional[BaseException] = exc
  while current is not None and id(current) not in seen:
    seen.add(id(current))
    if isinstance(
        current, subprocess.CalledProcessError
    ) and _is_docker_invocation(current.cmd):
      stderr = current.stderr
      if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", "replace")
      normalized = str(stderr or "").lower()
      if _KEY_CONFLICT_SIGNAL in normalized:
        return "docker_key_conflict"
      if _OPERATION_IN_PROGRESS_SIGNAL in normalized:
        return "docker_operation_in_progress"
    current = current.__cause__ or current.__context__
  return None


class DockerCalledProcessError(subprocess.CalledProcessError):
  """CalledProcessError whose str() includes the docker stderr tail.

  The stock __str__ prints only "Command '...' returned non-zero exit
  status N." — which is what lands in skip_reason when a container start
  fails, hiding the actual daemon error. Including stderr preserves the
  underlying cause, such as a name conflict, memory limit, or missing image.
  isinstance-compatible with CalledProcessError for existing handlers.
  """

  def __str__(self):
    base = super().__str__()
    err = self.stderr
    if isinstance(err, bytes):
      err = err.decode(errors="replace")
    err = (err or "").strip()
    return f"{base} stderr: {err[-400:]}" if err else base


def run_docker(
    args: List[str],
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    **kwargs,
) -> subprocess.CompletedProcess:
  """subprocess.run(["docker", *args]) with a bounded wall-clock.

  On timeout, returns a synthetic CompletedProcess with returncode=124
  (the coreutils timeout convention) instead of raising, so call sites'
  returncode/stdout checks degrade gracefully rather than crashing a
  worker that was only doing best-effort cleanup.

  check=True failures re-raise as DockerCalledProcessError so the docker
  stderr (the real cause) survives into recorded error strings.
  """
  cmd = ["docker", *args]
  try:
    return subprocess.run(cmd, timeout=timeout, **kwargs)
  except subprocess.CalledProcessError as e:
    raise DockerCalledProcessError(
        e.returncode, e.cmd, output=e.output, stderr=e.stderr
    ) from None
  except subprocess.TimeoutExpired:
    msg = f"docker {' '.join(args[:2])} timed out after {timeout}s"
    print(msg)
    text = kwargs.get("text") or kwargs.get("universal_newlines")
    if kwargs.get("check"):
      # check=True callers rely on an exception for failure handling —
      # a silent synthetic CompletedProcess would let them proceed against
      # a container that never started.
      raise subprocess.CalledProcessError(124, cmd, output=None, stderr=msg)
    empty = "" if text else b""
    return subprocess.CompletedProcess(
        cmd, returncode=124, stdout=empty, stderr=msg if text else msg.encode()
    )
