#!/usr/bin/env python3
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

"""Start an unscored OpenClaw gateway for local integration debugging.

Run from the repository root with:
    python -m dev.openclaw_gateway --model google/gemini-2.5-flash

This command uses host networking, not the scored benchmark isolation boundary.
"""

import argparse
import os
import shutil
import subprocess
import sys

from multiverse.config import AGENT_TURN_DEADLINE_SECONDS
from multiverse.credentials.environment import require_vertex_disabled_in_env_file
from multiverse.credentials.environment import VertexRoutingUnsupportedError
from multiverse.harnesses.openclaw.backend import _step
from multiverse.harnesses.openclaw.backend import _wait_for_gateway
from multiverse.harnesses.openclaw.backend import setup_openclaw_container
from multiverse.model_registry.model_config import get_model_configuration
from multiverse.model_registry.model_config import validate_vertex_disabled_for_model


def main() -> int:
  parser = argparse.ArgumentParser(
      description="Start an unscored OpenClaw gateway for manual debugging."
  )
  parser.add_argument("--container", default="openclaw-harness")
  parser.add_argument("--port", type=int, default=18789)
  parser.add_argument("--rest_port", type=int, default=7018)
  parser.add_argument("--model", required=True)
  parser.add_argument("--token", default=None)
  parser.add_argument("--workspace", default="/tmp/openclaw-harness")
  parser.add_argument("--env_file", default=".env")
  parser.add_argument(
      "--turn_deadline_seconds",
      type=int,
      default=AGENT_TURN_DEADLINE_SECONDS,
  )
  parser.add_argument("--wait", action="store_true")
  parser.add_argument("--rm_existing", action="store_true")
  args = parser.parse_args()

  # Reject Vertex AI routing, which is not supported, before removing a
  # container or rewriting config.
  require_vertex_disabled_in_env_file(args.env_file)
  validate_vertex_disabled_for_model(args.model)

  print(
      "WARNING: manual OpenClaw mode is for debugging only. It uses host "
      "networking and is not eligible for benchmark scoring.",
      file=sys.stderr,
  )
  if args.rm_existing:
    subprocess.run(["docker", "rm", "-f", args.container], capture_output=True)

  os.makedirs(args.workspace, exist_ok=True)
  config_dir = os.path.join(args.workspace, "config")
  if os.path.isdir(config_dir):
    shutil.rmtree(config_dir)

  try:
    manual_model_info = get_model_configuration(args.model)
  except VertexRoutingUnsupportedError:
    raise
  except Exception:
    manual_model_info = None

  info = setup_openclaw_container(
      container_name=args.container,
      port=args.port,
      rest_port=args.rest_port,
      model=args.model,
      token=args.token,
      workspace=args.workspace,
      env_file=args.env_file,
      turn_deadline_seconds=args.turn_deadline_seconds,
      model_info=manual_model_info,
  )
  print(f"container={info['container_name']}")
  print(f"port={info['port']}")
  print(f"workspace={info['workspace']}")

  if args.wait:
    if not _wait_for_gateway(args.port, log_progress=True):
      print(
          f"ERROR: gateway did not become ready on :{args.port}",
          file=sys.stderr,
      )
      _dump_logs_and_cleanup(args.container)
      return 1
    _step("ready")
    print("ready=true")
  return 0


def _dump_logs_and_cleanup(container: str, tail: int = 15) -> None:
  """Show a failed debug gateway's log tail and remove the exact container."""
  logs = subprocess.run(["docker", "logs", container], capture_output=True)
  combined = (logs.stdout + logs.stderr).decode("utf-8", errors="replace")
  for line in combined.splitlines()[-tail:]:
    print(line, file=sys.stderr)
  subprocess.run(["docker", "rm", "-f", container], capture_output=True)


if __name__ == "__main__":
  raise SystemExit(main())
