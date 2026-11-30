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

# Start OpenHands in Docker for manual harness testing.
#
# Workspace prep (mcp.json) is delegated to
# `python -m multiverse.harnesses.openhands`,
# which is also used by runner.py. The actual `openhands --headless ... -t TASK`
# invocation stays here because it's interactive (task prompt + streaming).
#
# Prerequisites:
#   multiverse harness_serve <sample_id> --port 7018 --mcp_port 7019
#
# Usage:
#   dev/run_openhands.sh "List my contacts using the multiverse MCP tools"
#   dev/run_openhands.sh "List my contacts" gemini/gemini-2.5-flash
#
# Note: Model names use LiteLLM format (gemini/ prefix, not google/).

set -euo pipefail

SCRIPT_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
export PYTHONPATH="${SCRIPT_ROOT}:${SCRIPT_ROOT}/cli${PYTHONPATH:+:${PYTHONPATH}}"

TASK="${1:?Usage: dev/run_openhands.sh \"task prompt\" [model]}"
MODEL="${2:-gemini/gemini-2.5-flash}"
MCP_PORT="${MCP_PORT:-7019}"
HARNESS_REST="${HARNESS_REST:-http://localhost:7018}"
CONTAINER_NAME="openhands-harness"
WORKSPACE="/tmp/openhands-harness"

# All vars in .env are forwarded into the container via --env-file below.
# OpenHands' --override-with-envs requires LLM_API_KEY explicitly. Resolution order:
#   1. If .env defines LLM_API_KEY directly (use this for vLLM, Ollama,
#      LiteLLM proxy, or any custom/self-hosted setup — also set LLM_BASE_URL
#      in .env if needed), use it as-is.
#   2. Otherwise derive the provider-specific key from $MODEL's prefix
#      (e.g. "anthropic/..." → ANTHROPIC_API_KEY).
if [ ! -f .env ]; then
  echo "ERROR: .env not found in $(pwd)"
  exit 1
fi

# Validate both the raw/configured model route and the selected environment
# before reading credentials, probing the harness, or removing a container.
if [ ! -x .venv/bin/python ]; then
  echo "ERROR: .venv/bin/python is required for route validation"
  exit 1
fi
.venv/bin/python - "$MODEL" <<'PY'
import sys

from multiverse.credentials.environment import require_vertex_disabled_in_env_file
from multiverse.credentials.environment import VertexRoutingUnsupportedError
from multiverse.model_registry.model_config import validate_vertex_disabled_for_model

try:
    require_vertex_disabled_in_env_file(".env")
    validate_vertex_disabled_for_model(sys.argv[1])
except VertexRoutingUnsupportedError as error:
    raise SystemExit(f"ERROR: {error}") from None
PY

set -a
. ./.env
set +a

if [ -z "${LLM_API_KEY:-}" ]; then
  PROVIDER="${MODEL%%/*}"
  KEY_VAR="$(echo "$PROVIDER" | tr '[:lower:]-' '[:upper:]_')_API_KEY"
  LLM_API_KEY="${!KEY_VAR:-}"
  if [ -z "$LLM_API_KEY" ]; then
    echo "ERROR: cannot resolve LLM_API_KEY for model '$MODEL'."
    echo "  - Standard provider: set $KEY_VAR=... in .env"
    echo "  - Custom/self-hosted (vLLM, Ollama, proxies): set LLM_API_KEY=... in .env directly"
    echo "    (and LLM_BASE_URL=... if your endpoint needs it)"
    exit 1
  fi
fi

if ! curl -s "$HARNESS_REST/_control/health" | grep -q "ok"; then
  echo "ERROR: Harness server not running. Start it first:"
  echo "  multiverse harness_serve <sample_id> --port 7018 --mcp_port 7019"
  exit 1
fi

docker rm -f "$CONTAINER_NAME" 2>/dev/null || true

source .venv/bin/activate
python -m multiverse.harnesses.openhands \
    --mcp-port "$MCP_PORT" \
    --workspace "$WORKSPACE"

echo "=== OpenHands Harness Runner ==="
echo "Model: $MODEL"
echo "Task:  $TASK"
echo "MCP:   localhost:$MCP_PORT/sse"
echo ""

curl -s -X DELETE "$HARNESS_REST/_control/call_log" > /dev/null

docker run --rm \
  --name "$CONTAINER_NAME" \
  --network host \
  -e SANDBOX_USER_ID=$(id -u) \
  --env-file .env \
  -e GEMINI_USE_VERTEX= \
  -e GOOGLE_GENAI_USE_VERTEXAI= \
  -e ANTHROPIC_VERTEX_USE_GCP_METADATA= \
  -e ANTHROPIC_VERTEX_PROJECT_ID= \
  -e CLOUD_ML_REGION= \
  -e GCLOUD_PROJECT= \
  -e GOOGLE_CLOUD_API_KEY= \
  -e GOOGLE_APPLICATION_CREDENTIALS= \
  -e GOOGLE_CLOUD_PROJECT= \
  -e GOOGLE_CLOUD_PROJECT_ID= \
  -e GOOGLE_CLOUD_LOCATION= \
  -e GOOGLE_VERTEX_PROJECT= \
  -e GOOGLE_VERTEX_LOCATION= \
  -e VERTEXAI_API_BASE= \
  -e VERTEXAI_CREDENTIALS= \
  -e VERTEXAI_LOCATION= \
  -e VERTEXAI_PROJECT= \
  -e VERTEX_API_BASE= \
  -e VERTEX_CREDENTIALS= \
  -e VERTEX_LOCATION= \
  -e VERTEX_PROJECT= \
  -e DEFAULT_VERTEXAI_LOCATION= \
  -e DEFAULT_VERTEXAI_PROJECT= \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v "$WORKSPACE:/root/.openhands" \
  --add-host host.docker.internal:host-gateway \
  python:3.12-slim \
  bash -c "apt-get update -qq && apt-get install -qq -y git > /dev/null 2>&1 && \
           pip install -q uv && uv tool install -q 'openhands==1.36.1' --python 3.12 && \
           export PATH=\$HOME/.local/bin:\$PATH && \
           LLM_MODEL=$MODEL LLM_API_KEY=$LLM_API_KEY \
           openhands --headless --override-with-envs -t '$TASK'"

echo ""
echo "=== Call log ==="
curl -s "$HARNESS_REST/_control/call_log" | python3 -c "
import sys, json
d = json.load(sys.stdin)
print(f'Calls: {d[\"count\"]}')
for c in d['calls']:
    print(f'  {c[\"tool_name\"]}({json.dumps(c[\"args\"])[:80]})')
"
