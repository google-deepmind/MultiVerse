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

FROM python:3.12.5-slim-bookworm AS api-content

ARG CONTENT_TAR

RUN mkdir -p /content
COPY ${CONTENT_TAR} /tmp/multiverse-content.tar
# Archive mtimes are observable to connector code. Normalize them so the same
# bytes cannot behave differently because of packaging timestamps.
RUN tar --extract --file=/tmp/multiverse-content.tar \
      --directory=/content --no-same-owner && \
  find /content -depth -exec touch -h --date='@0' {} + && \
  rm /tmp/multiverse-content.tar

FROM python:3.12.5-slim-bookworm

ARG APP_GID
ARG CONTENT_TAR
ARG API_VERSION
RUN case "$API_VERSION" in v1.0.0|v1.1.0) ;; *) echo "Set API_VERSION to v1.0.0 or v1.1.0" >&2; exit 1;; esac
ENV MULTIVERSE_API_CONTENT_TAR=${CONTENT_TAR} \
    MULTIVERSE_API_VERSION=${API_VERSION} \
    MULTIVERSE_IMAGE_API_VERSION=${API_VERSION}

# Set working directory
COPY --from=api-content /content /content

# Copy and extract the caller-selected API archive. There is deliberately no
# default: the archive lives under api_runtime/, so a
# non-versioned fallback can silently select the wrong API or simply not exist.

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
COPY multiverse/exceptions.py ./multiverse/exceptions.py
# Task JSON helpers shared by the runtime and the tools.
COPY multiverse/schema/ ./multiverse/schema/
RUN mkdir -p ./multiverse/providers && touch ./multiverse/providers/__init__.py
COPY multiverse/providers/provider_capacity.py ./multiverse/providers/provider_capacity.py
COPY multiverse/providers/provider_proxy.py ./multiverse/providers/provider_proxy.py
COPY cli/multiverse_cli/__init__.py ./multiverse_cli/__init__.py
COPY cli/multiverse_cli/release.py ./multiverse_cli/release.py
COPY multiverse/tool_server/ ./multiverse/tool_server/
# Shared REST/MCP surface manifest. Vendored under a top-level name so the slim
# image need not ship the full harness package.
COPY multiverse/harnesses/openclaw/policy.py ./tool_server_surface_policy.py
# The surface policy imports the small, versioned projection contract at its
# canonical package path.
COPY multiverse/harnesses/openclaw/projection.py ./multiverse/harnesses/openclaw/projection.py
# Ship the logger at its canonical package path. The rest of multiverse.utils
# remains outside this deliberately small server image.
COPY multiverse/utils/__init__.py ./multiverse/utils/__init__.py
COPY multiverse/utils/db_init_filter.py ./multiverse/utils/db_init_filter.py
COPY multiverse/utils/deadline.py ./multiverse/utils/deadline.py
COPY multiverse/utils/exception_log.py ./multiverse/utils/exception_log.py
COPY multiverse/utils/secure_output.py ./multiverse/utils/secure_output.py

# Normalize after every COPY. BuildKit recreates directory entries during the
# cross-stage and source copies, and connector code can observe those mtimes.
# A canonical final value keeps equivalent runtime builds deterministic.
RUN find /content -depth -exec touch -h --date='@0' {} +

# Tool API port (REST) and MCP port (SSE)
EXPOSE 8000 9000

# Sample JSON is mounted at runtime via -v
# Entrypoint runs harness server for a given sample
ENTRYPOINT [".venv/bin/python", "-m", "multiverse.tool_server.harness_server"]
CMD ["--sample", "/content/tool_use_metadata.json", "--port", "8000", "--mcp-port", "9000"]
