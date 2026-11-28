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

# MultiVerse task visualizer: self-contained image.
#
# `multiverse visualize` builds and runs this image. To build it by hand, run
# from the repository root (the image needs pyproject.toml and uv.lock for the
# `apis` extra, which the API packages import when a task is initialized):
#   docker build -f visualizer/Dockerfile -t multiverse-visualizer .
# Run (publish only the visualizer port on loopback):
#   docker run --rm --init -p 127.0.0.1:7500:7500 multiverse-visualizer
# Playground instances run INSIDE the container (one subprocess per instance)
# on private ports; the visualizer proxies browser requests to them.
#
# The first stage builds the visualizer page and the desktop GUI with Node, so
# the host needs neither Node nor a prebuilt frontend. The tools and state
# bundle is a checked-in artifact under visualizer/bundles/.

FROM node:24-bookworm-slim AS frontend

WORKDIR /src/visualizer

# Dependencies first, so that a source edit reuses the installed packages.
COPY visualizer/frontend/package.json visualizer/frontend/package-lock.json frontend/
RUN npm --prefix frontend ci
COPY visualizer/desktop-gui/frontend/package.json visualizer/desktop-gui/frontend/package-lock.json desktop-gui/frontend/
RUN npm --prefix desktop-gui/frontend ci

# Both pages import the shared logo assets from branding/.
COPY visualizer/branding branding
COPY visualizer/frontend frontend
RUN npm --prefix frontend run build
COPY visualizer/desktop-gui desktop-gui
RUN npm --prefix desktop-gui/frontend run build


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

# Preserve both API releases. The resolver copies each into a separate
# content-addressed cache; the copies are made here once, so that a container
# does not make them again every time it starts.
COPY api_runtime /app/api_runtime
COPY cli/multiverse_cli/__init__.py /app/multiverse_cli/__init__.py
COPY cli/multiverse_cli/api_archive.py /app/multiverse_cli/api_archive.py
COPY cli/multiverse_cli/release.py /app/multiverse_cli/release.py
COPY cli/multiverse_cli/runtime.py /app/multiverse_cli/runtime.py
RUN PYTHONPATH=/app /app/.venv/bin/python -c "\
from multiverse_cli.release import SUPPORTED_API_VERSIONS; \
from multiverse_cli.runtime import resolve_api_runtime_root; \
[resolve_api_runtime_root(version, '/app') for version in SUPPORTED_API_VERSIONS]"

# Visualizer (backend, dataset importer, built pages and GUI bundles).
# Its task readers share the canonical, dependency-light task normalizer, and
# the importer reads a dataset as the evaluation does.
COPY multiverse/__init__.py /app/multiverse/__init__.py
COPY multiverse/config.py /app/multiverse/config.py
COPY multiverse/schema /app/multiverse/schema
COPY multiverse/benchmark/__init__.py /app/multiverse/benchmark/__init__.py
COPY multiverse/benchmark/tasks.py /app/multiverse/benchmark/tasks.py
COPY multiverse/utils/__init__.py /app/multiverse/utils/__init__.py
COPY multiverse/utils/db_init_filter.py /app/multiverse/utils/db_init_filter.py
COPY visualizer/backend /app/visualizer/backend
COPY visualizer/scripts/import_dataset.py /app/visualizer/scripts/import_dataset.py
COPY visualizer/bundles /app/visualizer/bundles
COPY --from=frontend /src/visualizer/frontend/dist /app/visualizer/frontend/dist
# The desktop bundle is the tools and state bundle with the desktop page laid
# over its page, as visualizer/desktop-gui/build.sh composes it.
RUN cp -a /app/visualizer/bundles/default /app/visualizer/.desktop-bundle
COPY --from=frontend /src/visualizer/desktop-gui/frontend/dist /app/visualizer/.desktop-bundle/gui/frontend/dist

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
