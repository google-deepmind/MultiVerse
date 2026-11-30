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

set -euo pipefail

visualizer_dir=$(cd "$(dirname "$0")/.." && pwd)
source_file="$visualizer_dir/gui-frontend/index.html"
mode=${1:-build}

if [[ ! -f "$source_file" ]]; then
  echo "Missing GUI frontend source: $source_file" >&2
  exit 1
fi

output_dir="$visualizer_dir/bundles/default/gui/frontend/dist"
favicon_assets=(
  favicon.svg
  favicon.ico
  favicon-32.png
)
brand_assets=(multiverse-service-orbit-mark.svg multiverse-service-orbit-mark-inverse.svg "${favicon_assets[@]}")
if [[ "$mode" == "--check" ]]; then
  cmp "$source_file" "$output_dir/index.html"
  test -d "$output_dir/assets"
  for asset in "${brand_assets[@]}"; do
    cmp "$visualizer_dir/branding/$asset" "$output_dir/assets/$asset"
  done
else
  mkdir -p "$output_dir/assets"
  install -m 0644 "$source_file" "$output_dir/index.html"
  for asset in "${brand_assets[@]}"; do
    install -m 0644 "$visualizer_dir/branding/$asset" "$output_dir/assets/$asset"
  done
  rm -f "$output_dir/assets/app.js" "$output_dir/assets/styles.css"
  touch "$output_dir/assets/.gitkeep"
fi

# iOS can request the touch icon directly at the root of each app.
for public in "$output_dir" "$visualizer_dir/frontend/public" "$visualizer_dir/desktop-gui/frontend/public"; do
  if [[ "$mode" == "--check" ]]; then
    cmp "$visualizer_dir/branding/apple-touch-icon.png" "$public/apple-touch-icon.png"
  else
    install -m 0644 "$visualizer_dir/branding/apple-touch-icon.png" "$public/apple-touch-icon.png"
  fi
done

# Keep both Vite public directories in sync with the shared official favicons.
for frontend in "$visualizer_dir/frontend" "$visualizer_dir/desktop-gui/frontend"; do
  for asset in "${favicon_assets[@]}"; do
    if [[ "$mode" == "--check" ]]; then
      cmp "$visualizer_dir/branding/$asset" "$frontend/public/assets/$asset"
    else
      mkdir -p "$frontend/public/assets"
      install -m 0644 "$visualizer_dir/branding/$asset" "$frontend/public/assets/$asset"
    fi
  done
done
