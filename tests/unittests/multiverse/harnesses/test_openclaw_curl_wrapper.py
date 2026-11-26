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

"""Behavioral tests for OpenClaw's root-owned MultiVerse curl wrapper."""

from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from pathlib import Path
import socket
import subprocess
import threading

_REPOSITORY_ROOT = Path(__file__).resolve().parents[4]
_WRAPPER = _REPOSITORY_ROOT / "docker/openclaw-sandbox/curl-wrapper.sh"


def _testable_wrapper(tmp_path: Path, fake_curl: Path) -> Path:
  """Copy the production wrapper with only its fixed curl path substituted."""
  source = _WRAPPER.read_text(encoding="utf-8")
  expected = 'readonly REAL_CURL="/usr/libexec/multiverse/curl-real"'
  assert source.count(expected) == 1
  script = tmp_path / "curl"
  script.write_text(
      source.replace(expected, f'readonly REAL_CURL="{fake_curl}"'),
      encoding="utf-8",
  )
  script.chmod(0o755)
  return script


def _environment() -> dict[str, str]:
  return {
      "PATH": "/usr/bin:/bin",
      "MULTIVERSE_OPENCLAW_LEASE_ID": "a" * 32,
      "MULTIVERSE_OPENCLAW_LEASE_TOKEN": "b" * 64,
  }


def test_wrapper_finishes_real_http_response_before_consumer_exits(tmp_path):
  body = b"x" * (2 * 1024 * 1024)
  server_completed = threading.Event()
  server_failed = threading.Event()

  class Handler(BaseHTTPRequestHandler):

    def do_GET(self):  # noqa: N802 - stdlib handler API
      self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
      self.send_response(200)
      self.send_header("Content-Length", str(len(body)))
      self.end_headers()
      try:
        for offset in range(0, len(body), 16 * 1024):
          self.wfile.write(body[offset : offset + 16 * 1024])
          self.wfile.flush()
      except (BrokenPipeError, ConnectionResetError):
        server_failed.set()
      else:
        server_completed.set()

    def log_message(self, _format, *_args):
      return

  server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
  server_thread = threading.Thread(target=server.serve_forever, daemon=True)
  server_thread.start()
  wrapper = _testable_wrapper(tmp_path, Path("/usr/bin/curl"))
  process = None
  try:
    process = subprocess.Popen(
        [str(wrapper), "-sS", f"http://127.0.0.1:{server.server_port}/"],
        env=_environment(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert process.stdout is not None
    assert process.stdout.read(1) == b"x"
    process.stdout.close()
    assert process.wait(timeout=10) == 0
    assert server_completed.wait(timeout=2)
    assert not server_failed.is_set()
  finally:
    if process is not None and process.poll() is None:
      process.kill()
      process.wait(timeout=2)
    server.shutdown()
    server.server_close()
    server_thread.join(timeout=2)


def test_wrapper_preserves_curl_failure_status_and_partial_output(tmp_path):
  fake_curl = tmp_path / "curl-real"
  fake_curl.write_text("#!/bin/sh\nprintf partial\nexit 28\n", encoding="utf-8")
  fake_curl.chmod(0o755)
  wrapper = _testable_wrapper(tmp_path, fake_curl)

  result = subprocess.run(
      [str(wrapper)],
      env=_environment(),
      check=False,
      capture_output=True,
  )

  assert result.returncode == 28
  assert result.stdout == b"partial"
