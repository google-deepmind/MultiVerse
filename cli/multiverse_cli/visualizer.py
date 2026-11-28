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

"""Arguments and Docker commands of `multiverse visualize`.

The task visualizer runs in one Docker image. The tasks of a dataset are
imported once into a Docker volume named after the dataset references, and a
container serves them from that volume.
"""

import hashlib
import json
import re
import subprocess
import time
import urllib.error
import urllib.request

DOCKERFILE = "visualizer/Dockerfile"
IMAGE_TAG = "multiverse-visualizer"
# The port the visualizer listens on inside its container.
CONTAINER_PORT = 7500
# Dataset files downloaded by an import are kept for the next import.
HUB_CACHE_VOLUME = "multiverse-visualizer-hub-cache"
HUB_TOKEN_ENV = "HF_TOKEN"

_VOLUME_PREFIX = "multiverse-visualizer"
_PYTHON = "/app/.venv/bin/python"
_IMPORTER = "/app/visualizer/scripts/import_dataset.py"
_MANIFEST = "/data/dataset-manifest.json"
_REFERENCE_RE = re.compile(
    r"hf://datasets/(?P<repository>[^/]+/[^/@]+)(?:@(?P<revision>[^/]+))?"
    r"/data/(?P<setting>[^/]+)(?:/.*)?"
)


def spread_list_options(args, names):
  """Rewrite `--settings ST MT` as `--settings ST --settings MT`.

  The named options take a list of values separated by spaces. The list ends
  at the next option or at the end of the command line.
  """
  args = list(args)
  spread = []
  index = 0
  while index < len(args):
    argument = args[index]
    index += 1
    if argument not in names:
      spread.append(argument)
      continue
    values = []
    while index < len(args) and not args[index].startswith("-"):
      values.append(args[index])
      index += 1
    if not values:
      # Left as it is: the parser reports the option without a value.
      spread.append(argument)
    for value in values:
      spread.extend([argument, value])
  return spread


def data_volume(references):
  """The Docker volume that holds the imported tasks of these references."""
  references = sorted(references)
  digest = hashlib.sha256("\n".join(references).encode()).hexdigest()[:10]
  matches = [_REFERENCE_RE.fullmatch(reference) for reference in references]
  if not all(matches):
    return f"{_VOLUME_PREFIX}-{digest}"
  first = matches[0]
  label = "-".join([
      first["repository"],
      first["revision"] or "default",
      *(match["setting"] for match in matches),
  ])
  label = re.sub(r"[^A-Za-z0-9_.]+", "-", label).strip("-.")[:80]
  return f"{_VOLUME_PREFIX}-{label}-{digest}"


def read_manifest(image, volume):
  """The manifest of the tasks imported into a volume, or None without one."""
  result = subprocess.run(
      [
          "docker",
          "run",
          "--rm",
          "-v",
          f"{volume}:/data",
          "--entrypoint",
          "/bin/sh",
          image,
          "-c",
          f"cat {_MANIFEST} 2>/dev/null",
      ],
      capture_output=True,
      text=True,
      check=False,
  )
  if result.returncode != 0 or not result.stdout.strip():
    return None
  try:
    manifest = json.loads(result.stdout)
  except ValueError:
    return None
  return manifest if isinstance(manifest, dict) else None


def describe_manifest(manifest):
  """One line that names the imported tasks and their source."""
  counts = ", ".join(
      f"{count} {setting}" for setting, count in manifest["counts"].items()
  )
  return (
      f"{manifest['repository']}@{manifest['revision']} (commit"
      f" {manifest['resolved_revision'][:12]}, imported"
      f" {manifest['imported_at'][:10]}): {manifest['total']} tasks ({counts})"
  )


def import_command(image, volume, references, *, pass_token):
  """The container that imports the tasks of the references into a volume."""
  command = [
      "docker",
      "run",
      "--rm",
      "-v",
      f"{volume}:/data",
      "-v",
      f"{HUB_CACHE_VOLUME}:/hub-cache",
      "-e",
      "HF_HOME=/hub-cache",
  ]
  if pass_token:
    # Named without a value: Docker takes the value from this process, and
    # it does not appear in the command line.
    command.extend(["-e", HUB_TOKEN_ENV])
  command.extend(["--entrypoint", _PYTHON, image, _IMPORTER, "--input"])
  command.extend(references)
  command.extend(["--data_dir", "/data"])
  return command


def serve_command(image, volume, port, api_version):
  """The container that serves the tasks of a volume on a loopback port."""
  return [
      "docker",
      "run",
      "--rm",
      # The visualizer starts a subprocess for each task environment and each
      # playground; an init process reaps the ones that have ended.
      "--init",
      "-p",
      f"127.0.0.1:{port}:{CONTAINER_PORT}",
      "-v",
      f"{volume}:/data",
      "-e",
      f"MULTIVERSE_API_VERSION={api_version}",
      image,
  ]


def wait_until_ready(process, port, *, timeout=300.0, interval=0.5):
  """Wait until the visualizer answers; False if its container ended first."""
  url = f"http://127.0.0.1:{port}/api/config"
  deadline = time.monotonic() + timeout
  while time.monotonic() < deadline:
    if process.poll() is not None:
      return False
    try:
      with urllib.request.urlopen(url, timeout=2) as response:
        if response.status == 200:
          return True
    except (urllib.error.URLError, OSError):
      pass
    time.sleep(interval)
  return False
