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

# MultiVerse Sample Visualizer — self-contained image.
#
# Build from the multiverse repo root (needs its pyproject/uv.lock for the
# `apis` extra, which the API packages import at DB-init time):
#   docker build -f visualizer/Dockerfile -t multiverse-visualizer .
# Run (publish only the visualizer port on loopback):
#   docker run -p 127.0.0.1:7500:7500 multiverse-visualizer
# Playground instances run INSIDE the container (subprocess-per-instance) on
# private ports; the authenticated visualizer proxies browser requests to them.
#
# The visualizer frontend must be prebuilt before docker build (npm is
# deliberately absent from the image):
#   cd visualizer/frontend && npm ci && npm run build
# GUI bundles are prebuilt artifacts checked in under visualizer/bundles/.

FROM python:3.12-slim-bookworm

# Native build deps for the apis extra (duckdb/lxml/etc. ship wheels for
# linux/amd64; build-essential covers the stragglers).
RUN apt-get update && apt-get install -y --no-install-recommends \
      git build-essential python3-dev \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir uv

WORKDIR /app

# multiverse dependency set (apis extra) + GUI server deps.
COPY pyproject.toml uv.lock ./
COPY cli/pyproject.toml ./cli/pyproject.toml
RUN uv sync --frozen --extra apis --no-dev \
    && uv pip install starlette "uvicorn[standard]" time-machine fastapi

# Preserve both API releases. The host resolver copies each into a separate
# content-addressed cache when its environment is configured.
COPY api_runtime /app/api_runtime
COPY cli/multiverse_cli/__init__.py /app/multiverse_cli/__init__.py
COPY cli/multiverse_cli/api_archive.py /app/multiverse_cli/api_archive.py
COPY cli/multiverse_cli/release.py /app/multiverse_cli/release.py
COPY cli/multiverse_cli/runtime.py /app/multiverse_cli/runtime.py

# Visualizer (backend + prebuilt frontend + prebuilt GUI bundles).
# Its task readers share the canonical, dependency-light task normalizer.
COPY multiverse/__init__.py /app/multiverse/__init__.py
COPY multiverse/schema /app/multiverse/schema
COPY multiverse/utils/__init__.py /app/multiverse/utils/__init__.py
COPY multiverse/utils/db_init_filter.py /app/multiverse/utils/db_init_filter.py
COPY visualizer/backend /app/visualizer/backend
COPY visualizer/frontend/dist /app/visualizer/frontend/dist
COPY visualizer/bundles /app/visualizer/bundles

ENV MULTIVERSE_API_VERSION=v1.1.0 \
    PYTHONPATH=/app \
    VIZ_GUI_BUNDLE=/app/visualizer/bundles/default \
    VIZ_DATA_DIR=/data \
    VIZ_HOST=0.0.0.0 \
    VIZ_GUI_HOST=127.0.0.1 \
    VIZ_PLAYGROUND_PORT_RANGE=10000-10020

EXPOSE 7500

WORKDIR /app/visualizer
ENTRYPOINT ["/app/.venv/bin/python", "-m", "backend.run"]
