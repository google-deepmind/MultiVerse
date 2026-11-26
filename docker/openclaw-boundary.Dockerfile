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

## Trusted control-plane image: holds the lease-bound MultiVerse REST gate and
## narrow network relays. The untrusted OpenClaw shell never runs in this image.
FROM python:3.12-alpine3.22@sha256:a190708a2dec1bd18b1decb539f8e8f5407abaa9bf39cacda583f7f8c11db322

LABEL org.opencontainers.image.title="MultiVerse OpenClaw network boundary" \
      org.opencontainers.image.description="Lease-bound REST gate and narrow TCP relays for the OpenClaw sandbox"

RUN apk add --no-cache openssh-client socat \
    && addgroup -g 1000 gateway-probe \
    && adduser -D -H -u 1000 -G gateway-probe gateway-probe

COPY multiverse/harnesses/openclaw/rest_gate.py \
    /opt/multiverse/openclaw_rest_gate.py
COPY multiverse/harnesses/openclaw/policy.py \
    /opt/multiverse/multiverse/harnesses/openclaw/policy.py
COPY multiverse/harnesses/openclaw/projection.py \
    /opt/multiverse/multiverse/harnesses/openclaw/projection.py
COPY multiverse/tool_server/filesystem.py \
    /opt/multiverse/multiverse/tool_server/filesystem.py
COPY cli/multiverse_cli/__init__.py \
    /opt/multiverse/multiverse_cli/__init__.py
COPY cli/multiverse_cli/release.py \
    /opt/multiverse/multiverse_cli/release.py

USER 65534:65534
ENTRYPOINT ["python", "/opt/multiverse/openclaw_rest_gate.py"]
