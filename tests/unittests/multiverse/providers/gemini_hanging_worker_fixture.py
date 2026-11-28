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

"""No-network subprocess fixture for the Gemini cancellation-boundary smoke."""

import json
import os
import sys
import time


def main():
  request = json.load(sys.stdin)
  stderr_bytes = int(request.get("stderr_bytes", 0))
  chunk = b"x" * (64 * 1024)
  while stderr_bytes > 0:
    current = chunk[:stderr_bytes]
    sys.stderr.buffer.write(current)
    stderr_bytes -= len(current)
  marker = str(request.get("stderr_marker", ""))
  if marker:
    sys.stderr.write(marker)
  sys.stderr.flush()

  pid_path = request.get("pid_path")
  if pid_path:
    with open(pid_path, "w", encoding="utf-8") as handle:
      handle.write(str(os.getpid()))
      handle.flush()
  if request.get("return_success"):
    json.dump(
        {"protocol_version": 2, "ok": True, "response": {}},
        sys.stdout,
    )
    sys.stdout.flush()
    return
  time.sleep(60)


if __name__ == "__main__":
  main()
