#!/bin/bash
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

# Development workflow script for multiverse evaluation framework
# 
# Starts a long-running Docker container with source code mounted as volumes
# for rapid iteration. Container stays running (tail -f /dev/null) for
# interactive exec sessions.
#
# Usage: ./run_dev.sh <task_id> <model> <eval_name> [auto]
#
# Set MULTIVERSE_DATASET and MULTIVERSE_API_VERSION for the selected release.

SCRIPT_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
export PYTHONPATH="${SCRIPT_ROOT}:${SCRIPT_ROOT}/cli${PYTHONPATH:+:${PYTHONPATH}}"
if ! TOOL_VERSION=$(python3 -c \
    'from multiverse_cli.release import get_api_version; print(get_api_version())'); then
    exit 1
fi
export MULTIVERSE_API_VERSION="$TOOL_VERSION"
IMAGE_NAME="multiverse-dev"
DATASET="${MULTIVERSE_DATASET:-}"

TMP_SAMPLES_DIR="./tmp_samples"

# Parse arguments
if [ "$#" -lt 3 ]; then
    echo "Error: Missing required arguments"
    echo ""
    echo "Usage: $0 <task_id> <model_name> <eval_name> [auto]"
    echo ""
    echo "Arguments are POSITIONAL (not flags):"
    echo "  <task_id>          Sample ID from the dataset"
    echo "  <model_name>        Model to use (e.g., gemini_3_1_pro_high, openai/gpt-4o)"
    echo "  <eval_name>         Name for this evaluation run (used as container name)"
    echo "  [auto]              Use 'auto' to run evaluation automatically and stop container"
    echo ""
    echo "Examples:"
    echo "  # Interactive mode (container stays running)"
    echo "  $0 'Agent-328_edge_1-Merged.ipynb' 'gemini-1.5-pro-latest' 'dev-test'"
    echo ""
    echo "  # Auto mode (runs evaluation with ADK agent and exits)"
    echo "  $0 'Agent-328_edge_1-Merged.ipynb' 'gemini-1.5-pro-latest' 'dev-test' auto"
    echo ""
    echo "Set MULTIVERSE_DATASET to a dataset reference, for example"
    echo "  hf://datasets/google/MultiVerse@v1.1.0/data/ST"
    echo "or a local Parquet task file or directory."
    echo "Set MULTIVERSE_API_VERSION=v1.0.0 or v1.1.0 (default)."
    exit 1
fi

TASK_ID="$1"
MODEL_NAME="$2"
EVAL_NAME="$3"
ARG4="${4:-}"

# Check if auto mode
AUTO_MODE=false
if [ "$ARG4" = "auto" ]; then
    AUTO_MODE=true
elif [ -n "$ARG4" ]; then
    echo "Error: The fourth argument may only be 'auto'."
    exit 1
fi

# Validate arguments
if [[ -z "$EVAL_NAME" || "$EVAL_NAME" == --* ]]; then
    echo "Error: Invalid eval_name. Got: '$EVAL_NAME'"
    echo ""
    echo "Usage: $0 <task_id> <model_name> <eval_name> [auto]"
    echo "Example: $0 'Agent-328_edge_1-Merged.ipynb' 'gemini-1.5-pro-latest' 'dev-test'"
    exit 1
fi

# Reject raw and models.json-resolved Vertex routes before dependency sync,
# image work, or temporary/workspace creation.
if [ ! -x .venv/bin/python ]; then
    echo "Error: .venv/bin/python is required for route validation."
    exit 1
fi
if ! .venv/bin/python - "$MODEL_NAME" <<'PY'
import sys

from multiverse.credentials.environment import require_vertex_disabled_in_env_file
from multiverse.credentials.environment import VertexRoutingUnsupportedError
from multiverse.models.model_config import validate_vertex_disabled_for_model

try:
    require_vertex_disabled_in_env_file(".env")
    validate_vertex_disabled_for_model(sys.argv[1])
except VertexRoutingUnsupportedError as error:
    raise SystemExit(f"ERROR: {error}") from None
PY
then
    exit 1
fi

# `--env-file` cannot delete names from its input. Materialize one private,
# short-lived copy without the Vertex AI selector and ADC fields, which are
# not supported, and mount only that copy into the development container.
if ! SANITIZED_ENV_FILE=$(mktemp "${TMPDIR:-/tmp}/multiverse-dev-env.XXXXXX"); then
    echo "Error: failed to allocate a sanitized environment file."
    exit 1
fi
trap 'rm -f "$SANITIZED_ENV_FILE" "${TMP_SAMPLE_HOST:-}" "${DEV_IMAGE_ID_FILE:-}"' EXIT
if [ -f .env ]; then
    if ! awk '!/^[[:space:]]*(export[[:space:]]+)?(GEMINI_USE_VERTEX|GOOGLE_GENAI_USE_VERTEXAI|ANTHROPIC_VERTEX_USE_GCP_METADATA|ANTHROPIC_VERTEX_PROJECT_ID|CLOUD_ML_REGION|GCLOUD_PROJECT|GOOGLE_CLOUD_API_KEY|GOOGLE_APPLICATION_CREDENTIALS|GOOGLE_CLOUD_PROJECT|GOOGLE_CLOUD_PROJECT_ID|GOOGLE_CLOUD_LOCATION|GOOGLE_VERTEX_PROJECT|GOOGLE_VERTEX_LOCATION|VERTEXAI_API_BASE|VERTEXAI_CREDENTIALS|VERTEXAI_LOCATION|VERTEXAI_PROJECT|VERTEX_API_BASE|VERTEX_CREDENTIALS|VERTEX_LOCATION|VERTEX_PROJECT|DEFAULT_VERTEXAI_LOCATION|DEFAULT_VERTEXAI_PROJECT)[[:space:]]*(=|$)/' \
        .env > "$SANITIZED_ENV_FILE"; then
        echo "Error: failed to sanitize .env."
        exit 1
    fi
fi
if ! chmod 600 "$SANITIZED_ENV_FILE"; then
    echo "Error: failed to secure the sanitized environment file."
    exit 1
fi

echo "Using debranded APIs ${TOOL_VERSION} (image: ${IMAGE_NAME})"
echo "Arguments: task_id='$TASK_ID', model='$MODEL_NAME', eval_name='$EVAL_NAME'"
echo ""

# Verify uv is installed
if ! command -v uv &> /dev/null; then
    echo "Error: uv is not installed. Please install it first:"
    echo "  curl -LsSf https://astral.sh/uv/install.sh | sh"
    exit 1
fi

if [ -z "$DATASET" ]; then
    echo "Error: no dataset was given."
    echo "Set MULTIVERSE_DATASET to a dataset reference or a local Parquet task file or directory."
    exit 1
fi
if [[ "$DATASET" != hf://* ]] && [ ! -e "$DATASET" ]; then
    echo "Error: Dataset '$DATASET' not found."
    echo "Set MULTIVERSE_DATASET to an existing Parquet task file or directory."
    exit 1
fi

# Locate the selected release archive before building a development image.
if ! CONTENT_TAR=$(.venv/bin/python - <<'PY'
import click
from multiverse_cli.runtime import resolve_content_tar

try:
    print(resolve_content_tar())
except click.ClickException as error:
    raise SystemExit(str(error)) from None
PY
); then
    exit 1
fi

# Create temporary sample file
mkdir -p "$TMP_SAMPLES_DIR"
TMP_FILE_BASE=$(mktemp "${TMP_SAMPLES_DIR}/eval_sample.XXXXXX")
if [ $? -ne 0 ] || [ -z "$TMP_FILE_BASE" ]; then
    echo "Error: Failed to create a temporary file base in '$TMP_SAMPLES_DIR'."
    exit 1
fi
TMP_SAMPLE_HOST="${TMP_FILE_BASE}.json"
mv "$TMP_FILE_BASE" "$TMP_SAMPLE_HOST"
# Always build from this checkout; Docker can reuse unchanged layers.
# Launch the result of this build even if another launch updates the tag.
DEV_IMAGE_ID_FILE="${TMP_FILE_BASE}.image-id"
echo "Building development image '$IMAGE_NAME' from the current checkout..."
if ! docker build \
    --iidfile "$DEV_IMAGE_ID_FILE" \
    --build-arg APP_GID="$(id -g)" \
    --build-arg CONTENT_TAR="$CONTENT_TAR" \
    --build-arg API_VERSION="$TOOL_VERSION" \
    -t "$IMAGE_NAME" \
    -f docker/dev.Dockerfile .; then
  echo "Error: Development image build failed; no container was started." >&2
  exit 1
fi
if ! DEV_IMAGE_ID=$(cat "$DEV_IMAGE_ID_FILE") || [[ -z "$DEV_IMAGE_ID" ]]; then
  echo "Error: Docker build did not report an image to launch." >&2
  exit 1
fi
echo "Development image built successfully."

# Sync host dependencies (for sample extraction script)
echo "Syncing dependencies with uv..."
uv sync
if [ $? -ne 0 ]; then
    echo "Error: Failed to sync dependencies with uv"
    exit 1
fi

uv pip install -e cli/ -q

echo "Using the canonical debranded task schema."

# Extract sample from the dataset
PYTHON_CMD="python"
if [ -z "$VIRTUAL_ENV" ]; then
    PYTHON_CMD="uv run python"
fi

echo "Extracting sample: $TASK_ID from $DATASET..."
$PYTHON_CMD - "$DATASET" "$TASK_ID" "$TMP_SAMPLE_HOST" <<'PY'
import sys
import json
from multiverse.benchmark.tasks import parse_samples

dataset, task_id_to_find, output_file = sys.argv[1:]

all_tasks = parse_samples(dataset)

found_task = None
for task in all_tasks:
    if str(task.get('task_id')) == task_id_to_find:
        found_task = task
        break

if not found_task:
    print(f'Error: Sample with task_id \"{task_id_to_find}\" not found.', file=sys.stderr)
    sys.exit(1)

with open(output_file, 'w') as f:
    json.dump(found_task, f, indent=2)

print(f'Sample extracted to {output_file}')
PY
if [ $? -ne 0 ]; then
    exit 1
fi

# Start Docker container with mounted volumes
CONTAINER_NAME="$(echo "$EVAL_NAME" | tr '_' '-')"
HOST_PROJECT_ROOT=$(pwd)

echo ""
echo "============================================================"
echo "Starting development container..."
echo "============================================================"
echo "Container name: $CONTAINER_NAME"
echo "Sample: $TASK_ID"
echo "Model: $MODEL_NAME"
echo "Eval name: $EVAL_NAME"
echo "============================================================"
echo ""

# models.json is an optional local override (see multiverse/models/configs/README.md).
# Mount it only when present: binding a missing file makes Docker create an
# empty directory at /content/models.json, which the model loader cannot read.
MODELS_JSON_MOUNT=()
if [ -f "${HOST_PROJECT_ROOT}/models.json" ]; then
    MODELS_JSON_MOUNT=(-v "${HOST_PROJECT_ROOT}/models.json:/content/models.json")
fi

docker run -d --rm \
    --network="host" \
    --name "$CONTAINER_NAME" \
    --env-file "$SANITIZED_ENV_FILE" \
    -e MULTIVERSE_API_VERSION="$TOOL_VERSION" \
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
    -v "${HOST_PROJECT_ROOT}/multiverse:/content/multiverse" \
    -v "$(readlink -f "$SANITIZED_ENV_FILE"):/content/.env:ro" \
    "${MODELS_JSON_MOUNT[@]}" \
    -v "$(readlink -f "$TMP_SAMPLE_HOST"):/content/tool_use_metadata.json" \
    -v "${HOST_PROJECT_ROOT}/output/dev_results:/content/results" \
    --entrypoint "tail" \
    "$DEV_IMAGE_ID" \
    "-f" "/dev/null" > /dev/null

if [ $? -ne 0 ]; then
    echo ""
    echo "Error: Failed to start container"
    exit 1
fi

# Auto mode: Run evaluation and stop container
if [ "$AUTO_MODE" = true ]; then
    echo ""
    echo "============================================================"
    echo "✓ Container started in AUTO MODE"
    echo "============================================================"
    echo ""
    echo "Running evaluation with ADK agent..."
    echo "Results will be saved to: ${HOST_PROJECT_ROOT}/output/dev_results/$CONTAINER_NAME/$MODEL_NAME/"
    echo ""
    
    docker exec "$CONTAINER_NAME" python -m multiverse.execution.worker \
        --agent adk_agent \
        --action_model "$MODEL_NAME" \
        --eval_name "$EVAL_NAME"
    
    EVAL_EXIT_CODE=$?
    
    echo ""
    echo "Stopping container..."
    docker stop "$CONTAINER_NAME" > /dev/null
    
    if [ $EVAL_EXIT_CODE -eq 0 ]; then
        echo ""
        echo "============================================================"
        echo "✓ Evaluation completed successfully!"
        echo "============================================================"
        echo ""
        echo "Results location:"
        echo "  ${HOST_PROJECT_ROOT}/output/dev_results/$CONTAINER_NAME/<MODEL_NAME>/*.json"
        echo ""
        echo "View results:"
        echo "  ls -lh ${HOST_PROJECT_ROOT}/output/dev_results/$CONTAINER_NAME"
    else
        echo ""
        echo "============================================================"
        echo "✗ Evaluation failed with exit code $EVAL_EXIT_CODE"
        echo "============================================================"
        exit $EVAL_EXIT_CODE
    fi
    
    exit 0
fi

# Colors for better visibility
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

echo ""
echo "============================================================"
echo "✓ Development container is ready!"
echo "============================================================"
echo ""
echo "Your source code is mounted as volumes. Edit files on your host"
echo "and changes will be reflected immediately inside the container."
echo ""
echo "Results will be saved to:"
echo "  ${HOST_PROJECT_ROOT}/output/dev_results/$CONTAINER_NAME/$MODEL_NAME/*.json"
echo ""
echo "Next steps:"
echo ""
echo "  1. In a SEPARATE TERMINAL, exec into the container:"
echo -e "     ${YELLOW}docker exec -it $CONTAINER_NAME /bin/bash${NC}"
echo ""
echo "  2. Inside the container, run your evaluation with ADK agent:"
echo -e "     ${YELLOW}python -m multiverse.execution.worker \\\\${NC}"
echo -e "       ${YELLOW}--agent adk_agent \\\\${NC}"
echo -e "       ${YELLOW}--action_model $MODEL_NAME \\\\${NC}"
echo -e "       ${YELLOW}--eval_name $EVAL_NAME${NC}"
echo ""
echo "  3. Without ADK agent (optional):"
echo -e "     ${YELLOW}python -m multiverse.execution.worker \\\\${NC}"
echo -e "       ${YELLOW}--action_model $MODEL_NAME \\\\${NC}"
echo -e "       ${YELLOW}--eval_name $EVAL_NAME${NC}"
echo ""
echo "  4. View results on your host:"
echo -e "     ${YELLOW}ls -lh ${HOST_PROJECT_ROOT}/output/dev_results/$CONTAINER_NAME/$MODEL_NAME/${NC}"
echo ""
echo "  5. Stop the container when done:"
echo -e "     ${YELLOW}docker stop $CONTAINER_NAME${NC}"
echo ""
echo "============================================================"
