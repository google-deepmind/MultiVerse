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

# Start the visualizer with both public API releases and their shared GUI bundle.
# Usage: run.sh [python] [api-version] (defaults to the repository's .venv/bin/python,
# which needs the `apis` extra plus the visualizer dependencies).
set -euo pipefail

VIS_DIR=$(cd "$(dirname "$0")/.." && pwd)
MULTIVERSE_ROOT=$(cd "$VIS_DIR/.." && pwd)
PYTHON=${1:-"$MULTIVERSE_ROOT/.venv/bin/python"}
export MULTIVERSE_API_VERSION=${2:-${MULTIVERSE_API_VERSION:-v1.1.0}}

GUI_BUNDLE="$VIS_DIR/bundles/default"
if [[ "${VIZ_DESKTOP_GUI:-0}" == "1" ]]; then
  GUI_BUNDLE="$VIS_DIR/.desktop-bundle"
  if [[ ! -f "$GUI_BUNDLE/gui/frontend/dist/index.html" ]]; then
    echo "Build the desktop first: bash $VIS_DIR/desktop-gui/build.sh" >&2
    exit 1
  fi
fi

export VIZ_GUI_BUNDLE=${VIZ_GUI_BUNDLE:-$GUI_BUNDLE}
export PYTHONPATH="$MULTIVERSE_ROOT:$MULTIVERSE_ROOT/cli${PYTHONPATH:+:$PYTHONPATH}"

cd "$VIS_DIR"
exec "$PYTHON" -m backend.run
