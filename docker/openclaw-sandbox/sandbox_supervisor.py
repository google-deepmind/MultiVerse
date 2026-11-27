#!/usr/bin/python3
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

"""Root PID 1 for Dropbear plus authenticated descendant cleanup."""

from __future__ import annotations

import hmac
from http.server import BaseHTTPRequestHandler
from http.server import HTTPServer
import json
import os
import re
import signal
import subprocess
import threading
import time

_MODEL_UID = 10001
_LEASE_ID = re.compile(r"^[0-9a-f]{32}$")
_SECRET = os.environ.get("MULTIVERSE_SANDBOX_CLEANUP_SECRET", "")
_SECRET_HEADER = "X-MultiVerse-Sandbox-Cleanup-Secret"
_MAX_BODY = 4096
_SWEEP_LOCK = threading.Lock()


class CleanupServer(HTTPServer):
  """Single-request authenticated control server with bounded socket reads."""

  request_queue_size = 2

  def get_request(self):
    connection, address = super().get_request()
    connection.settimeout(5.0)
    return connection, address


def _model_pids() -> list[int]:
  result = []
  for entry in os.scandir("/proc"):
    if not entry.name.isdigit():
      continue
    pid = int(entry.name)
    try:
      with open(f"/proc/{pid}/status", encoding="utf-8") as status_file:
        uid_line = next(line for line in status_file if line.startswith("Uid:"))
      uids = {int(value) for value in uid_line.split()[1:5]}
    except (FileNotFoundError, PermissionError, StopIteration, ValueError):
      continue
    if _MODEL_UID in uids:
      result.append(pid)
  return sorted(result)


def _signal_all(pids: list[int], signum: int) -> None:
  for pid in pids:
    try:
      os.kill(pid, signum)
    except ProcessLookupError:
      pass


def _sweep_model_processes() -> list[int]:
  with _SWEEP_LOCK:
    for _ in range(6):
      pids = _model_pids()
      if not pids:
        return []
      _signal_all(pids, signal.SIGTERM)
      deadline = time.monotonic() + 0.25
      while time.monotonic() < deadline and _model_pids():
        time.sleep(0.01)
      remaining = _model_pids()
      _signal_all(remaining, signal.SIGKILL)
      time.sleep(0.05)
    return _model_pids()


class CleanupHandler(BaseHTTPRequestHandler):
  protocol_version = "HTTP/1.1"
  server_version = "MultiVerseSandboxCleanup/1"
  sys_version = ""

  def log_message(self, format: str, *args) -> None:
    print(f"sandbox-cleanup: {format % args}", flush=True)

  def _reply(self, status: int, payload: dict) -> None:
    body = json.dumps(payload, separators=(",", ":")).encode()
    self.send_response(status)
    self.send_header("Content-Type", "application/json")
    self.send_header("Content-Length", str(len(body)))
    self.send_header("Connection", "close")
    self.end_headers()
    self.wfile.write(body)
    self.close_connection = True

  def do_POST(self) -> None:
    if self.path != "/_control/processes/sweep":
      self._reply(404, {"detail": "unknown cleanup path"})
      return
    secrets = self.headers.get_all(_SECRET_HEADER, failobj=[]) or []
    if len(secrets) != 1 or not hmac.compare_digest(secrets[0], _SECRET):
      self._reply(403, {"detail": "cleanup authentication failed"})
      return
    if self.headers.get("Transfer-Encoding"):
      self._reply(400, {"detail": "streaming bodies are not accepted"})
      return
    lengths = self.headers.get_all("Content-Length", failobj=[]) or []
    try:
      length = int(lengths[0]) if len(lengths) == 1 else -1
    except ValueError:
      length = -1
    if length < 0 or length > _MAX_BODY:
      self._reply(400, {"detail": "invalid cleanup body length"})
      return
    try:
      raw_body = self.rfile.read(length)
    except OSError:
      self._reply(408, {"detail": "cleanup body read timed out"})
      return
    try:
      payload = json.loads(raw_body)
    except (UnicodeDecodeError, json.JSONDecodeError):
      self._reply(400, {"detail": "cleanup body must be JSON"})
      return
    if (
        not isinstance(payload, dict)
        or set(payload) != {"lease_id"}
        or not isinstance(payload["lease_id"], str)
        or not _LEASE_ID.fullmatch(payload["lease_id"])
    ):
      self._reply(400, {"detail": "cleanup body is invalid"})
      return
    remaining = _sweep_model_processes()
    if remaining:
      self._reply(
          500,
          {
              "status": "dirty",
              "remaining_user_processes": len(remaining),
          },
      )
      return
    self._reply(200, {"status": "clean", "remaining_user_processes": 0})

  def _method_not_allowed(self) -> None:
    self._reply(405, {"detail": "method is not allowed"})

  do_CONNECT = _method_not_allowed
  do_DELETE = _method_not_allowed
  do_GET = _method_not_allowed
  do_HEAD = _method_not_allowed
  do_OPTIONS = _method_not_allowed
  do_PATCH = _method_not_allowed
  do_PUT = _method_not_allowed
  do_TRACE = _method_not_allowed


def main() -> int:
  if os.getuid() != 0 or not re.fullmatch(r"[0-9a-f]{64}", _SECRET):
    raise SystemExit("sandbox supervisor requires root and a 32-byte secret")
  dropbear_env = {
      name: value
      for name, value in os.environ.items()
      if name != "MULTIVERSE_SANDBOX_CLEANUP_SECRET"
  }
  dropbear = subprocess.Popen(
      [
          "/usr/sbin/dropbear",
          "-F",
          "-E",
          "-s",
          "-g",
          "-w",
          "-j",
          "-k",
          "-P",
          "/run/openclaw/dropbear.pid",
          "-p",
          "2222",
          "-r",
          "/run/openclaw/ssh_host_ed25519_key",
      ],
      env=dropbear_env,
  )
  server = CleanupServer(("0.0.0.0", 2223), CleanupHandler)
  server_thread = threading.Thread(target=server.serve_forever, daemon=True)
  server_thread.start()

  stopping = False

  def stop(_signum, _frame):
    nonlocal stopping
    stopping = True
    try:
      dropbear.terminate()
    except ProcessLookupError:
      pass

  signal.signal(signal.SIGTERM, stop)
  signal.signal(signal.SIGINT, stop)
  try:
    while not stopping:
      try:
        pid, status = os.waitpid(-1, os.WNOHANG)
      except ChildProcessError:
        pid, status = 0, 0
      if pid == dropbear.pid:
        return os.waitstatus_to_exitcode(status)
      time.sleep(0.05)
  finally:
    server.shutdown()
    server.server_close()
    if dropbear.poll() is None:
      dropbear.kill()
      dropbear.wait(timeout=5)
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
