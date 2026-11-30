#!/usr/bin/env bash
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

# Remove labeled containers left by dead MultiVerse runs on this Linux host.
# Use with a local Docker daemon: owner PIDs are checked against local /proc.
set -euo pipefail

usage() {
  echo "Usage: $0"
  echo "Remove only MultiVerse containers whose labeled owner PID is gone."
}

if [[ $# -gt 0 ]]; then
  if [[ $# -eq 1 && ( "$1" == "--help" || "$1" == "-h" ) ]]; then
    usage
    exit 0
  fi
  echo "Error: unsupported arguments: $*" >&2
  usage >&2
  exit 2
fi

if [[ ! -d /proc/self ]]; then
  echo "Error: local Linux /proc is required to identify inactive runs." >&2
  exit 1
fi

container_ids=$(docker ps -aq --filter "label=multiverse-run-pid")
dead_containers=()
for cid in $container_ids; do
  if ! pid=$(docker inspect --format '{{ index .Config.Labels "multiverse-run-pid" }}' "$cid"); then
    echo "Skipping container $cid: owner label could not be inspected." >&2
    continue
  fi
  # Unknown ownership never authorizes deletion. Preserve live/reused PIDs.
  if [[ "$pid" =~ ^[1-9][0-9]*$ && ! -e "/proc/$pid" ]]; then
    dead_containers+=("$cid")
  fi
done

if [[ ${#dead_containers[@]} -gt 0 ]]; then
  docker rm -f "${dead_containers[@]}"
else
  echo "No containers with inactive MultiVerse owners found."
fi
