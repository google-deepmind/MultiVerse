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

# Development Dockerfile - Source code mounted as volumes for rapid iteration
# Built on every dev/run_dev.sh launch with the selected CONTENT_TAR.

ARG APP_GID=1000
ARG CONTENT_TAR

FROM python:3.12.5-slim-bookworm

ARG APP_GID
ARG CONTENT_TAR
ARG API_VERSION
RUN case "$API_VERSION" in v1.0.0|v1.1.0) ;; *) echo "Set API_VERSION to v1.0.0 or v1.1.0" >&2; exit 1;; esac
ENV MULTIVERSE_API_CONTENT_TAR=${CONTENT_TAR} \
    MULTIVERSE_API_VERSION=${API_VERSION} \
    MULTIVERSE_IMAGE_API_VERSION=${API_VERSION}

WORKDIR /content

# Extract the pinned debranded API runtime selected by run_dev.sh.
ADD ${CONTENT_TAR} /content

# Install OS dependencies (git for uv, cmake/build-essential/python3-dev for some Python packages)
RUN apt-get update && apt-get install -y git cmake build-essential python3-dev && rm -rf /var/lib/apt/lists/*

# Keep the package installer deterministic as well as the locked environment.
RUN pip install 'uv==0.13.4'

# Copy dependency files (cached layer - rarely changes)
COPY pyproject.toml uv.lock ./

# Install Python dependencies
# --frozen: Use exact versions from uv.lock for reproducible builds
# --extra apis: Include API simulation dependencies (needed for Docker runtime)
# --no-dev: Exclude development dependencies
RUN uv sync --frozen --extra apis --no-dev

# OpenClaw's terminal sealing imports the shared release identity, but this
# no-dev image intentionally does not install the full CLI package.
COPY cli/multiverse_cli/__init__.py ./multiverse_cli/__init__.py
COPY cli/multiverse_cli/release.py ./multiverse_cli/release.py
COPY cli/multiverse_cli/route_policy.py ./multiverse_cli/route_policy.py

# Change ownership to APP_GID for write permissions
# This allows non-root users to write results and logs
RUN chown -R root:${APP_GID} /content && \
    chmod -R g+w /content

# NOTE: Source code is NOT copied into image
# run_dev.sh mounts it as volumes for live editing:
# - multiverse/

# Entrypoint is overridden by run_dev.sh to: tail -f /dev/null
# This keeps container running for interactive exec sessions
