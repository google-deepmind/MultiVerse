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

"""Tests of the result viewer that `multiverse eval` runs beside its evaluation."""

import socket
import sys
from unittest.mock import patch
import urllib.request

from click.testing import CliRunner
from multiverse_cli import commands
from multiverse_cli import runtime
from multiverse_cli import viewer_process
import pytest

# The class itself: a fixture of this folder replaces the name in the module
# for every test, so that no command under test starts a real viewer.
_ResultViewer = viewer_process.ResultViewer

# A stand-in for the viewer: a server that answers on the host and the port
# it is given, and says which evaluation it was started for.
_SERVER = """
import http.server, sys
evaluation, host, port = sys.argv[1], sys.argv[2], int(sys.argv[3])
class Handler(http.server.BaseHTTPRequestHandler):
  def do_GET(self):
    self.send_response(200)
    self.end_headers()
    self.wfile.write(evaluation.encode())
  def log_message(self, *arguments):
    pass
print("serving", evaluation, flush=True)
http.server.HTTPServer((host, port), Handler).serve_forever()
"""


def _stand_in(evaluation, host, port):
  return [sys.executable, "-c", _SERVER, evaluation, host, str(port)]


def _free_port():
  with socket.socket() as probe:
    probe.bind(("127.0.0.1", 0))
    return probe.getsockname()[1]


def _alive(pid):
  try:
    with open(f"/proc/{pid}/stat", encoding="utf-8") as stat:
      # A process that ended and was not collected yet is a zombie.
      return stat.read().rsplit(")", 1)[1].split()[0] != "Z"
  except OSError:
    return False


def test_the_port_that_was_asked_for_is_used_when_it_is_free():
  port = _free_port()

  assert viewer_process.free_port("127.0.0.1", port) == port


def test_a_taken_port_gives_the_next_free_one():
  with socket.socket() as taken:
    taken.bind(("127.0.0.1", 0))
    taken.listen(1)
    port = taken.getsockname()[1]

    assert viewer_process.free_port("127.0.0.1", port) > port


def test_no_free_port_is_an_error_that_names_the_ports():
  with socket.socket() as taken:
    taken.bind(("127.0.0.1", 0))
    taken.listen(1)
    port = taken.getsockname()[1]

    with patch.object(viewer_process, "_PORTS_TRIED", 1):
      with pytest.raises(OSError, match=f"no free port from {port} to {port}"):
        viewer_process.free_port("127.0.0.1", port)


def test_the_address_to_open_names_this_machine_for_every_address():
  assert viewer_process.shown_address("127.0.0.1", 5000) == (
      "http://127.0.0.1:5000"
  )
  assert viewer_process.shown_address("::1", 5000) == "http://[::1]:5000"
  # 0.0.0.0 is where the viewer listens, not an address to open.
  for_every_address = viewer_process.shown_address("0.0.0.0", 5001)
  assert for_every_address.endswith(":5001")
  assert "0.0.0.0" not in for_every_address


def test_the_viewer_runs_while_it_is_entered_and_stops_after(tmp_path):
  log = tmp_path / "logs" / "viewer.log"
  port = _free_port()

  with _ResultViewer(
      "inkling-2-mini", port=port, log_path=str(log), command=_stand_in
  ) as viewer:
    assert viewer.address == f"http://127.0.0.1:{port}"
    assert viewer.problem is None
    with urllib.request.urlopen(viewer.address, timeout=5) as response:
      assert response.read() == b"inkling-2-mini"
    pid = viewer._process.pid
    assert _alive(pid)

  assert not _alive(pid)
  # What the viewer prints is in its log, not on the screen.
  assert log.read_text() == "serving inkling-2-mini\n"


def test_the_viewer_moves_to_the_next_port_when_its_port_is_taken(tmp_path):
  with socket.socket() as taken:
    taken.bind(("127.0.0.1", 0))
    taken.listen(1)
    port = taken.getsockname()[1]

    with _ResultViewer(
        "name", port=port, log_path=str(tmp_path / "v.log"), command=_stand_in
    ) as viewer:
      shown_port = int(viewer.address.rsplit(":", 1)[1])
      assert shown_port > port
      with urllib.request.urlopen(viewer.address, timeout=5) as response:
        assert response.status == 200


def test_a_viewer_that_does_not_start_leaves_a_reason_and_no_address(tmp_path):
  log = tmp_path / "viewer.log"

  def fails(*_arguments):
    return [sys.executable, "-c", "import sys; sys.exit('cannot serve')"]

  with _ResultViewer(
      "name", port=_free_port(), log_path=str(log), command=fails
  ) as viewer:
    assert viewer.address is None
    assert viewer.problem == f"it did not start; see {log}"

  assert "cannot serve" in log.read_text()


def test_the_viewer_of_an_evaluation_serves_before_its_first_result():
  command = viewer_process._viewer_command("inkling-2-mini", "0.0.0.0", 5003)

  assert command[1:4] == ["-m", "multiverse.results.viewer", "inkling-2-mini"]
  assert command[command.index("--host") + 1] == "0.0.0.0"
  assert command[command.index("--port") + 1] == "5003"
  assert "--await_runs" in command


class _RecordingViewer:
  """Stands in for the viewer in the command and records how it was made."""

  made = []
  address = "http://127.0.0.1:5000"
  problem = None

  def __init__(self, evaluation, **options):
    type(self).made.append((evaluation, options))
    self.entered = self.left = False

  def __enter__(self):
    self.entered = True
    return self

  def __exit__(self, *_exc):
    self.left = True


def _invoke_eval(arguments, viewer):
  viewer.made = []
  with (
      patch.object(commands._viewer_process, "ResultViewer", viewer),
      patch.object(
          commands, "_check_default_settings_or_exit", return_value=None
      ),
      patch.object(commands, "check_uv_installed"),
      patch.object(commands, "resolve_content_tar", return_value="content.tar"),
      patch.object(commands, "_sync_host_environment", return_value=False),
      patch.object(commands, "_preflight_dataset_or_exit"),
      patch.object(commands, "_preflight_samples_or_exit"),
      patch.object(
          commands, "_build_docker_image", return_value="sha256:" + "e" * 64
      ),
      patch.object(
          commands, "_run_evaluation_process", return_value=(0, None)
      ) as run,
      patch.object(
          commands, "_evaluation_display", wraps=commands._evaluation_display
      ) as display,
  ):
    result = CliRunner().invoke(
        commands.cli,
        [
            "eval",
            "--action_model",
            "some_model",
            "--settings",
            "ST",
            *arguments,
        ],
    )
  return result, run, display


def test_eval_starts_the_viewer_of_its_evaluation_and_says_where_it_is():
  result, run, display = _invoke_eval(
      ["--eval_name", "inkling-2-mini"], _RecordingViewer
  )

  assert result.exit_code == 0, result.output
  ((evaluation, options),) = _RecordingViewer.made
  # The evaluation, not one task setting of it: the viewer shows all four.
  assert evaluation == "inkling-2-mini"
  assert options["host"] == "127.0.0.1"
  assert options["port"] == 5000
  assert options["log_path"].endswith(".log")
  assert "viewer_console_" in options["log_path"]
  # The display gets the address, and the output without a display has it
  # in one line.
  assert display.call_args.kwargs["viewer_address"] == "http://127.0.0.1:5000"
  assert (
      "### Result viewer: http://127.0.0.1:5000 (it stops when this command"
      " ends) ###"
  ) in result.output
  assert run.called


def test_eval_passes_the_host_and_the_port_of_the_viewer():
  result, _, _ = _invoke_eval(
      [
          "--eval_name",
          "inkling-2-mini",
          "--viewer_host",
          "0.0.0.0",
          "--viewer_port",
          "8600",
      ],
      _RecordingViewer,
  )

  assert result.exit_code == 0, result.output
  ((_, options),) = _RecordingViewer.made
  assert (options["host"], options["port"]) == ("0.0.0.0", 8600)


def test_eval_without_a_name_starts_the_viewer_of_the_generated_name():
  result, run, display = _invoke_eval([], _RecordingViewer)

  assert result.exit_code == 0, result.output
  ((evaluation, _),) = _RecordingViewer.made
  assert evaluation == runtime.generated_eval_name("some_model", "llm_agent")
  assert display.call_args.kwargs["viewer_address"] == "http://127.0.0.1:5000"
  assert run.called


def test_a_viewer_that_cannot_start_does_not_stop_the_evaluation():
  class NoViewer(_RecordingViewer):
    address = None
    problem = "no free port from 5000 to 5049 on 127.0.0.1"

  result, run, display = _invoke_eval(["--eval_name", "name"], NoViewer)

  assert result.exit_code == 0, result.output
  assert (
      "The result viewer was not started: no free port from 5000 to 5049 on"
      " 127.0.0.1"
  ) in result.output
  assert display.call_args.kwargs["viewer_address"] is None
  assert run.called
