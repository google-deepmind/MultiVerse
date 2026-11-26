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

# Start an unscored OpenClaw instance for manual harness debugging.

set -euo pipefail

SCRIPT_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
export PYTHONPATH="${SCRIPT_ROOT}:${SCRIPT_ROOT}/cli${PYTHONPATH:+:${PYTHONPATH}}"

MODEL="${1:-google/gemini-2.5-flash}"
CONTAINER_NAME="openclaw-harness"
GATEWAY_PORT=18789
HARNESS_REST_URL="http://localhost:7018"
WORKSPACE="/tmp/openclaw-harness"

if [ ! -f .env ]; then
  echo "ERROR: .env not found in $(pwd)" >&2
  exit 1
fi

if [ ! -x .venv/bin/python ]; then
  echo "ERROR: .venv/bin/python not found; run 'uv sync' first." >&2
  exit 1
fi

if ! curl -s "$HARNESS_REST_URL/_control/health" | grep -q "ok"; then
  echo "ERROR: Harness server not running on $HARNESS_REST_URL." >&2
  echo "Start it first: multiverse harness_serve <task_id> --port 7018 --mcp_port 7019" >&2
  exit 1
fi

echo "WARNING: this is an unscored manual-debug path using host networking." >&2

.venv/bin/python -m scripts.dev.openclaw_gateway \
    --container "$CONTAINER_NAME" \
    --port "$GATEWAY_PORT" \
    --rest_port 7018 \
    --model "$MODEL" \
    --workspace "$WORKSPACE" \
    --rm_existing \
    --wait

echo
echo "OpenClaw debug gateway is ready at http://localhost:$GATEWAY_PORT"
echo "Inspect MultiVerse calls with:"
echo "  curl -s http://localhost:7018/_control/call_log | python3 -m json.tool"
echo "Stop with:"
echo "  docker rm -f $CONTAINER_NAME"
