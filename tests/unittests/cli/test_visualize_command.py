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

"""`multiverse visualize`: its arguments and the Docker commands it runs."""

import json
from pathlib import Path
import re
import shlex
import subprocess
from types import SimpleNamespace

from click.testing import CliRunner
from multiverse_cli import commands
from multiverse_cli import visualizer
import pytest

IMAGE = "sha256:" + "a" * 64
MANIFEST = {
    "repository": "google/MultiVerse",
    "revision": "v1.1.0",
    "resolved_revision": "7715b523935426e867c4405797148f2e480d8796",
    "imported_at": "2026-11-28T13:40:00+00:00",
    "counts": {"ST": 100, "MT": 100},
    "total": 200,
}


def reference(setting, version="v1.1.0"):
  return f"hf://datasets/google/MultiVerse@{version}/data/{setting}"


class Docker:
  """Stands in for Docker: records the commands and keeps one volume."""

  def __init__(self, monkeypatch, *, imported=False, import_status=0):
    self.imported = imported
    self.import_status = import_status
    self.builds = []
    self.runs = []
    self.served = []
    monkeypatch.setattr(commands, "_build_docker_image", self.build)
    monkeypatch.setattr(commands.subprocess, "run", self.run)
    monkeypatch.setattr(commands.subprocess, "Popen", self.serve)
    monkeypatch.setattr(visualizer, "wait_until_ready", lambda *args: True)
    monkeypatch.setattr(
        visualizer,
        "read_manifest",
        lambda image, volume: MANIFEST if self.imported else None,
    )

  def build(self, arguments):
    self.builds.append(arguments)
    return IMAGE

  def run(self, command, **kwargs):
    self.runs.append(command)
    if command[:3] == ["docker", "volume", "rm"]:
      self.imported = False
      return SimpleNamespace(returncode=0, stdout="", stderr="")
    if self.import_status == 0:
      self.imported = True
    return SimpleNamespace(returncode=self.import_status)

  def serve(self, command):
    self.served.append(command)
    return SimpleNamespace(wait=lambda timeout=None: 0)

  @property
  def imports(self):
    return [command for command in self.runs if "--input" in command]


def invoke(*arguments):
  return CliRunner().invoke(commands.cli, ["visualize", *arguments])


def imported_references(command):
  start = command.index("--input") + 1
  return command[start : command.index("--data_dir")]


def test_list_options_take_values_separated_by_spaces():
  spread = visualizer.spread_list_options(
      ["--settings", "ST", "MT", "--port", "7600", "--input", "a", "b"],
      ("--settings", "--input"),
  )
  assert spread == [
      "--settings",
      "ST",
      "--settings",
      "MT",
      "--port",
      "7600",
      "--input",
      "a",
      "--input",
      "b",
  ]
  # An option without a value is left for the parser to report.
  assert visualizer.spread_list_options(["--settings"], ("--settings",)) == [
      "--settings"
  ]
  assert visualizer.spread_list_options(
      ["--settings", "--refresh"], ("--settings",)
  ) == ["--settings", "--refresh"]


def test_the_default_is_the_four_settings_of_the_released_dataset(
    monkeypatch,
):
  monkeypatch.delenv("HF_TOKEN", raising=False)
  docker = Docker(monkeypatch)
  result = invoke()
  assert result.exit_code == 0, result.output
  assert docker.builds == [
      ["-f", "visualizer/Dockerfile", "-t", "multiverse-visualizer", "."]
  ]
  [command] = docker.imports
  assert imported_references(command) == [
      reference(setting) for setting in ("ST", "IF", "MT", "MTIF")
  ]
  assert IMAGE in command
  assert "HF_TOKEN" not in command
  [served] = docker.served
  assert "127.0.0.1:7500:7500" in served
  assert "MULTIVERSE_API_VERSION=v1.1.0" in served
  assert served[-1] == IMAGE
  assert "http://localhost:7500" in result.output
  assert "google/MultiVerse@v1.1.0 (commit 7715b5239354" in result.output


def test_settings_are_separated_by_spaces(monkeypatch):
  docker = Docker(monkeypatch)
  result = invoke(
      "--settings", "MT", "st", "--data_version", "1.0.0", "--port", "7611"
  )
  assert result.exit_code == 0, result.output
  # The order of the release, whatever the order on the command line.
  assert imported_references(docker.imports[0]) == [
      reference("ST", "v1.0.0"),
      reference("MT", "v1.0.0"),
  ]
  assert "127.0.0.1:7611:7500" in docker.served[0]


def test_the_api_release_is_selected_on_its_own(monkeypatch):
  docker = Docker(monkeypatch, imported=True)
  result = invoke("--data_version", "v1.0.0", "--api_version", "v1.0.0")
  assert result.exit_code == 0, result.output
  assert "MULTIVERSE_API_VERSION=v1.0.0" in docker.served[0]


@pytest.mark.parametrize(
    "arguments, message",
    [
        (["--settings", "ST,MT"], "separate task settings with spaces"),
        (["--settings", "ST", "XX"], "'XX' is not a task setting"),
        (["--settings", "ST", "ST"], "named more than once"),
        (["--settings"], "requires an argument"),
        (
            ["--input", "data/ST"],
            "--input takes Hugging Face dataset references",
        ),
        (
            ["--input", reference("ST"), "--settings", "ST"],
            "not combined with --settings or --data_version",
        ),
        (
            ["--input", reference("ST"), reference("ST")],
            "named more than once",
        ),
        (["--port", "0"], "'--port'"),
    ],
)
def test_arguments_are_checked_before_docker_is_used(
    monkeypatch, arguments, message
):
  docker = Docker(monkeypatch)
  result = invoke(*arguments)
  assert result.exit_code == 2, result.output
  assert message in result.output
  assert not docker.builds and not docker.runs and not docker.served


def test_references_of_another_dataset_are_separated_by_spaces(monkeypatch):
  docker = Docker(monkeypatch)
  second = "hf://datasets/example/tasks@v9/data/MT"
  first = "hf://datasets/example/tasks@v9/data/IF"
  result = invoke("--input", second, first)
  assert result.exit_code == 0, result.output
  assert imported_references(docker.imports[0]) == [first, second]


def test_imported_tasks_are_kept_for_the_next_call(monkeypatch):
  docker = Docker(monkeypatch, imported=True)
  result = invoke("--settings", "ST", "MT")
  assert result.exit_code == 0, result.output
  assert docker.runs == []
  assert len(docker.served) == 1
  assert "200 tasks (100 ST, 100 MT)" in result.output


def test_refresh_imports_the_tasks_again(monkeypatch):
  docker = Docker(monkeypatch, imported=True)
  result = invoke("--settings", "ST", "--refresh")
  assert result.exit_code == 0, result.output
  volume = visualizer.data_volume([reference("ST")])
  assert docker.runs[0] == ["docker", "volume", "rm", "--force", volume]
  assert len(docker.imports) == 1
  assert f"{volume}:/data" in docker.imports[0]
  assert f"{volume}:/data" in docker.served[0]


def test_a_failed_import_stops_before_the_visualizer_starts(monkeypatch):
  docker = Docker(monkeypatch, import_status=1)
  result = invoke("--settings", "ST")
  assert result.exit_code == 1, result.output
  assert "the tasks were not imported" in result.output
  assert docker.served == []


def test_the_hub_token_is_passed_by_name_only(monkeypatch):
  monkeypatch.setenv("HF_TOKEN", "private-test-token")
  docker = Docker(monkeypatch)
  result = invoke("--settings", "ST")
  assert result.exit_code == 0, result.output
  command = docker.imports[0]
  assert command[command.index("HF_TOKEN") - 1] == "-e"
  for recorded in (*docker.runs, *docker.served):
    assert "private-test-token" not in " ".join(recorded)
  # The serving container does not get the token at all.
  assert "HF_TOKEN" not in docker.served[0]
  assert "private-test-token" not in result.output


def test_a_container_that_stops_with_an_error_is_reported(monkeypatch):
  docker = Docker(monkeypatch, imported=True)
  monkeypatch.setattr(visualizer, "wait_until_ready", lambda *args: False)
  monkeypatch.setattr(
      commands.subprocess,
      "Popen",
      lambda command: SimpleNamespace(wait=lambda timeout=None: 125),
  )
  result = invoke("--settings", "ST")
  assert result.exit_code == 1, result.output
  assert "stopped with exit status 125" in result.output
  assert "is ready" not in result.output
  assert docker.runs == []


def test_a_volume_is_named_after_its_references():
  name = visualizer.data_volume([reference("MT"), reference("ST")])
  # A Docker volume name.
  assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name)
  assert name.startswith("multiverse-visualizer-google-MultiVerse-v1.1.0-")
  assert name == visualizer.data_volume([reference("ST"), reference("MT")])
  others = {
      visualizer.data_volume([reference("ST")]),
      visualizer.data_volume([reference("ST", "v1.0.0"), reference("MT")]),
      visualizer.data_volume(["hf://datasets/example/tasks/data/ST"]),
      visualizer.data_volume(["hf://not-a-dataset-reference"]),
  }
  assert name not in others and len(others) == 4
  for other in others:
    assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", other)


def test_the_manifest_is_read_from_the_volume(monkeypatch):
  answers = iter([
      SimpleNamespace(returncode=0, stdout=json.dumps(MANIFEST)),
      SimpleNamespace(returncode=1, stdout=""),
      SimpleNamespace(returncode=0, stdout="not json"),
  ])
  calls = []

  def run(command, **kwargs):
    calls.append(command)
    return next(answers)

  monkeypatch.setattr(visualizer.subprocess, "run", run)
  assert visualizer.read_manifest(IMAGE, "volume") == MANIFEST
  assert visualizer.read_manifest(IMAGE, "volume") is None
  assert visualizer.read_manifest(IMAGE, "volume") is None
  assert "volume:/data" in calls[0] and IMAGE in calls[0]


def test_readiness_ends_when_the_container_has_stopped(monkeypatch):
  monkeypatch.setattr(visualizer.time, "sleep", lambda seconds: None)

  def refuse(url, timeout):
    raise OSError("connection refused")

  monkeypatch.setattr(visualizer.urllib.request, "urlopen", refuse)
  polls = iter([None, None, 1])
  stopped = SimpleNamespace(poll=lambda: next(polls))
  assert visualizer.wait_until_ready(stopped, 7500) is False


def test_the_image_holds_what_the_importer_reads():
  root = Path(__file__).resolve().parents[3]
  dockerfile = (root / visualizer.DOCKERFILE).read_text()
  rules = (root / "visualizer/Dockerfile.dockerignore").read_text().splitlines()
  copied = {
      shlex.split(line)[1]
      for line in dockerfile.splitlines()
      if line.startswith("COPY ") and not line.startswith("COPY --from")
  }
  for source in (
      "multiverse/config.py",
      "multiverse/benchmark/__init__.py",
      "multiverse/benchmark/tasks.py",
      "visualizer/scripts/import_dataset.py",
  ):
    assert source in copied
    if source.startswith("multiverse/"):
      assert f"!{source}" in rules
  # Both pages are built in the image, and a host build does not replace them.
  assert "npm --prefix frontend run build" in dockerfile
  assert "npm --prefix desktop-gui/frontend run build" in dockerfile
  for ignored in (
      "visualizer/frontend/dist",
      "visualizer/desktop-gui/frontend/dist",
      "visualizer/.desktop-bundle",
  ):
    assert ignored in rules
  assert visualizer.CONTAINER_PORT == 7500 and "EXPOSE 7500" in dockerfile
