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

"""Tiny stdlib HTTP-to-ASGI server for the CPU Docker release gate only.

The container receives the same server-owned argv as vLLM. This fixture reads
only the host, port, and served-model values needed to expose a deterministic
dummy application behind the real :class:`InferenceGuard`.
"""

from __future__ import annotations

import asyncio
import errno
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import sys
from typing import Any
from urllib.parse import urlsplit

sys.path.insert(0, "/opt/multiverse")

from multiverse.vllm_deployment.inference_guard import InferenceGuard

_SERVED_MODEL_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,127}\Z")
_CACHE_PROBE = Path("/var/cache/multiverse-vllm/.cpu-write-probe")
_MODEL_PROBE = Path("/models/model/.cpu-write-probe")
_ROOTFS_PROBE = Path("/opt/multiverse/rootfs-write-probe")


def _single_option(arguments: list[str], name: str) -> str:
  positions = [index for index, item in enumerate(arguments) if item == name]
  if len(positions) != 1:
    raise RuntimeError(f"{name} must occur exactly once")
  position = positions[0]
  if position + 1 >= len(arguments):
    raise RuntimeError(f"{name} has no value")
  return arguments[position + 1]


def _process_status(name: str) -> str:
  prefix = name + ":"
  for line in (
      Path("/proc/self/status").read_text(encoding="ascii").splitlines()
  ):
    if line.startswith(prefix):
      return line.partition(":")[2].strip().split()[0]
  raise RuntimeError(f"process status field unavailable: {name}")


def _cache_write_probe() -> bytes:
  try:
    with _CACHE_PROBE.open("xb") as stream:
      stream.write(b"cpu-docker-gate\n")
      stream.flush()
      os.fsync(stream.fileno())
    _CACHE_PROBE.unlink()
  except OSError:
    try:
      _CACHE_PROBE.unlink(missing_ok=True)
    except OSError:
      pass
    return b"unexpected"
  return b"ok"


def _readonly_write_probe(path: Path, *, append: bool = False) -> bytes:
  flags = os.O_WRONLY | (os.O_APPEND if append else os.O_CREAT | os.O_EXCL)
  try:
    descriptor = os.open(path, flags, 0o600)
  except OSError as error:
    return b"erofs" if error.errno == errno.EROFS else b"unexpected"
  try:
    os.write(descriptor, b"cpu-docker-gate\n")
  finally:
    os.close(descriptor)
    if not append:
      try:
        path.unlink()
      except OSError:
        pass
  return b"writable"


async def _downstream_app(scope, receive, send) -> None:
  body = bytearray()
  while True:
    message = await receive()
    if message.get("type") != "http.request":
      continue
    body.extend(message.get("body", b""))
    if not message.get("more_body", False):
      break

  authorization_present = any(
      isinstance(item, (tuple, list))
      and len(item) == 2
      and item[0].lower() == b"authorization"
      for item in scope.get("headers", ())
  )
  path = scope.get("path")
  method = scope.get("method")
  if method == "GET" and path == "/v1/models":
    payload = {
        "object": "list",
        "data": [{"id": SERVED_MODEL, "object": "model"}],
    }
  elif method == "POST" and path == "/v1/chat/completions":
    payload = {
        "id": "cpu-docker-probe",
        "object": "chat.completion",
        "choices": [{
            "index": 0,
            "finish_reason": "stop",
            "message": {"role": "assistant", "content": "ok"},
        }],
    }
  else:
    payload = {"error": "guard_bypass"}

  encoded = json.dumps(
      payload, ensure_ascii=True, separators=(",", ":"), sort_keys=True
  ).encode("ascii")
  headers = [
      (b"content-type", b"application/json"),
      (b"content-length", str(len(encoded)).encode("ascii")),
      (
          b"x-cpu-probe-authorization-present",
          b"true" if authorization_present else b"false",
      ),
      (b"x-cpu-probe-euid", str(os.geteuid()).encode("ascii")),
      (b"x-cpu-probe-cap-eff", _process_status("CapEff").encode("ascii")),
      (
          b"x-cpu-probe-no-new-privs",
          _process_status("NoNewPrivs").encode("ascii"),
      ),
      (b"x-cpu-probe-cache-write", _cache_write_probe()),
      (b"x-cpu-probe-model-write", _readonly_write_probe(_MODEL_PROBE)),
      (
          b"x-cpu-probe-rootfs-write",
          _readonly_write_probe(_ROOTFS_PROBE, append=True),
      ),
  ]
  await send({"type": "http.response.start", "status": 200, "headers": headers})
  await send({"type": "http.response.body", "body": encoded})


GUARDED_APP: InferenceGuard | None = None
SERVED_MODEL = ""


class _Handler(BaseHTTPRequestHandler):
  protocol_version = "HTTP/1.1"

  def log_message(self, _format: str, *_arguments: Any) -> None:
    # Request paths and headers are deliberately absent from container logs.
    return

  def _dispatch(self) -> None:
    raw_length = self.headers.get("Content-Length", "0")
    try:
      length = int(raw_length)
    except ValueError:
      self.send_error(400)
      return
    if length < 0 or length > 2 * 1024 * 1024:
      self.send_error(413)
      return
    body = self.rfile.read(length)
    parsed = urlsplit(self.path)
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": self.request_version.removeprefix("HTTP/"),
        "method": self.command,
        "scheme": "http",
        "path": parsed.path,
        "raw_path": parsed.path.encode("ascii", errors="surrogateescape"),
        "query_string": parsed.query.encode("ascii", errors="surrogateescape"),
        "headers": [
            (
                name.lower().encode("ascii"),
                value.encode("latin-1"),
            )
            for name, value in self.headers.raw_items()
        ],
        "client": self.client_address,
        "server": self.server.server_address,
    }
    received = False
    messages: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
      nonlocal received
      if not received:
        received = True
        return {"type": "http.request", "body": body, "more_body": False}
      return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
      messages.append(message)

    if GUARDED_APP is None:
      self.send_error(500)
      return
    asyncio.run(GUARDED_APP(scope, receive, send))
    starts = [
        item for item in messages if item.get("type") == "http.response.start"
    ]
    if len(starts) != 1:
      self.send_error(500)
      return
    start = starts[0]
    self.send_response(int(start["status"]))
    for name, value in start.get("headers", ()):
      self.send_header(name.decode("ascii"), value.decode("latin-1"))
    self.end_headers()
    if self.command != "HEAD":
      for message in messages:
        if message.get("type") == "http.response.body":
          self.wfile.write(message.get("body", b""))

  do_GET = _dispatch
  do_POST = _dispatch
  do_PUT = _dispatch
  do_PATCH = _dispatch
  do_DELETE = _dispatch
  do_OPTIONS = _dispatch
  do_HEAD = _dispatch


class _Server(ThreadingHTTPServer):
  allow_reuse_address = True
  daemon_threads = True


def main() -> None:
  global GUARDED_APP
  global SERVED_MODEL
  arguments = sys.argv[1:]
  host = _single_option(arguments, "--host")
  port_text = _single_option(arguments, "--port")
  SERVED_MODEL = _single_option(arguments, "--served-model-name")
  if host != "0.0.0.0":
    raise RuntimeError("dummy server requires the reviewed container bind")
  if not port_text.isdecimal() or not (1024 <= int(port_text) <= 65535):
    raise RuntimeError("dummy server port is invalid")
  if not _SERVED_MODEL_RE.fullmatch(SERVED_MODEL) or ".." in SERVED_MODEL:
    raise RuntimeError("dummy served model is invalid")
  GUARDED_APP = InferenceGuard(_downstream_app)
  _Server((host, int(port_text)), _Handler).serve_forever()


if __name__ == "__main__":
  main()
