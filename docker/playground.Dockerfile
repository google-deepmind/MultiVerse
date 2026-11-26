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

ARG APP_GID=1000

FROM python:3.12.5-slim-bookworm

ARG APP_GID

# Set working directory
RUN mkdir -p /content

# Copy and extract the caller-selected, versioned API archive. There is no
# fallback because a direct build must not select an API version implicitly.
ARG CONTENT_TAR
ARG API_VERSION
RUN case "$API_VERSION" in v1.0.0|v1.1.0) ;; *) echo "Set API_VERSION to v1.0.0 or v1.1.0" >&2; exit 1;; esac
ENV MULTIVERSE_API_CONTENT_TAR=${CONTENT_TAR} \
    MULTIVERSE_API_VERSION=${API_VERSION} \
    MULTIVERSE_IMAGE_API_VERSION=${API_VERSION}
ADD ${CONTENT_TAR} /content

WORKDIR /content

# Install OS dependencies
RUN apt-get update && apt-get install -y git cmake
RUN apt-get install -y build-essential python3-dev && rm -rf /var/lib/apt/lists/*

# Keep the package installer deterministic as well as the locked environment.
RUN pip install 'uv==0.12.0'

# Copy dependency files for uv
COPY pyproject.toml uv.lock ./

# Install dependencies using uv (with apis extra for API simulation)
RUN uv sync --frozen --extra apis --no-dev

# Change ownership
RUN chown -R root:${APP_GID} /content && \
  chmod -R g+w /content

COPY multiverse/__init__.py ./multiverse/__init__.py
COPY multiverse/schema/ ./multiverse/schema/
COPY multiverse/tool_server/ ./multiverse/tool_server/
COPY cli/multiverse_cli/__init__.py ./multiverse_cli/__init__.py
COPY cli/multiverse_cli/release.py ./multiverse_cli/release.py

EXPOSE 8000

# Set entrypoint
ENTRYPOINT [".venv/bin/python", "-m", "multiverse.tool_server.playground_server"]
