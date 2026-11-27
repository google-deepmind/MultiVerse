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

# Start OpenCode in Docker with MCP connected to harness server.
#
# Thin wrapper around `python -m multiverse.harnesses.opencode`
# — that module owns the opencode.json generation and docker plumbing, and is
# also used by runner.py, so the two paths stay in sync automatically.
#
# Prerequisites:
#   multiverse harness_serve <sample_id> --port 7018 --mcp_port 7019
#
# Usage:
#   dev/run_opencode.sh                          # default: gemini model
#   dev/run_opencode.sh anthropic/claude-sonnet-4-20250514
#
# Stop:
#   docker stop opencode-harness

set -euo pipefail

SCRIPT_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
export PYTHONPATH="${SCRIPT_ROOT}:${SCRIPT_ROOT}/cli${PYTHONPATH:+:${PYTHONPATH}}"

MODEL="${1:-google/gemini-2.5-pro}"
CONTAINER_NAME="opencode-harness"
OPENCODE_PORT=4096
MCP_URL="http://localhost:7019/sse"
WORKSPACE="/tmp/opencode-harness-workspace"

if [ ! -f .env ]; then
  echo "ERROR: .env not found in $(pwd)"
  exit 1
fi

if ! curl -s http://localhost:7018/_control/health | grep -q "ok"; then
  echo "ERROR: Harness server not running on :7018. Start it first:"
  echo "  multiverse harness_serve <sample_id> --port 7018 --mcp_port 7019"
  exit 1
fi

source .venv/bin/activate

cat <<EOF

=== OpenCode Harness Runner ===
Model:     $MODEL
MCP:       $MCP_URL
Container: $CONTAINER_NAME
Server:    http://localhost:$OPENCODE_PORT

EOF

python -m multiverse.harnesses.opencode \
    --container "$CONTAINER_NAME" \
    --port "$OPENCODE_PORT" \
    --mcp-url "$MCP_URL" \
    --model "$MODEL" \
    --workspace "$WORKSPACE" \
    --rm-existing \
    --wait

cat <<EOF

=== Send prompts ===
  docker exec $CONTAINER_NAME opencode run --attach http://localhost:$OPENCODE_PORT "your prompt here"

  # Multi-turn (continues same session):
  docker exec $CONTAINER_NAME opencode run --attach http://localhost:$OPENCODE_PORT --continue "follow-up"

  # Check tool calls:
  curl -s http://localhost:7018/_control/call_log | python3 -m json.tool

  # Clear call log between turns:
  curl -s -X DELETE http://localhost:7018/_control/call_log

  # Stop:
  docker stop $CONTAINER_NAME
EOF
