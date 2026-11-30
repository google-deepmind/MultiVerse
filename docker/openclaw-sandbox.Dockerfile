# syntax=docker/dockerfile:1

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

# Untrusted agent-shell image: intentionally credential-free and isolated from
# MultiVerse except through the separately built OpenClaw boundary image.

FROM debian:bookworm-slim@sha256:7b140f374b289a7c2befc338f42ebe6441b7ea838a042bbd5acbfca6ec875818

LABEL org.opencontainers.image.title="MultiVerse OpenClaw SSH execution sandbox" \
      org.opencontainers.image.description="Credential-free shell with root-owned descendant cleanup"

# Python remains the root-owned PID 1 implementation runtime, but is not an
# admitted model-shell capability. Its interpreter inode is made root-only
# after installation, so every symlink to it is also inaccessible to uid 10001.
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      bash \
      ca-certificates \
      coreutils \
      curl \
      dropbear-bin \
      findutils \
      gawk \
      grep \
      gzip \
      iptables \
      jq \
      netcat-openbsd \
      python3 \
      sed \
      tar \
    && rm -rf /var/lib/apt/lists/* \
    && python_runtime="$(readlink -f /usr/bin/python3)" \
    && chown root:root "${python_runtime}" \
    && chmod 0700 "${python_runtime}" \
    && install -d -o root -g root -m 0555 /usr/libexec/multiverse \
    && mv /usr/bin/curl /usr/libexec/multiverse/curl-real \
    && groupadd --gid 10001 sandbox \
    && useradd \
      --uid 10001 \
      --gid 10001 \
      --home-dir /tmp/openclaw-home \
      --shell /bin/sh \
      --no-create-home \
      --no-log-init \
      sandbox \
    && install -d -o root -g root -m 0555 /opt/openclaw-sandbox/input \
    && install -o root -g root -m 0444 /dev/null \
      /opt/openclaw-sandbox/input/authorized_key \
    && find / -xdev -type f -perm /6000 -exec chmod a-s {} + \
    && ! find /etc/dropbear -maxdepth 1 -type f -name '*host_key' \
      -print -quit 2>/dev/null | grep -q .

COPY --chown=root:root --chmod=0555 \
  docker/openclaw-sandbox/entrypoint.sh \
  /usr/local/bin/openclaw-sandbox-entrypoint

COPY --chown=root:root --chmod=0555 \
  docker/openclaw-sandbox/firewall.sh \
  /usr/local/bin/openclaw-sandbox-firewall

COPY --chown=root:root --chmod=0555 \
  docker/openclaw-sandbox/curl-wrapper.sh \
  /usr/bin/curl

COPY --chown=root:root --chmod=0555 \
  docker/openclaw-sandbox/sandbox_supervisor.py \
  /usr/local/bin/openclaw-sandbox-supervisor

ENV HOME=/tmp/openclaw-home \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    LOGNAME=sandbox \
    TMPDIR=/tmp \
    USER=sandbox

USER root:root
WORKDIR /

EXPOSE 2222 2223

HEALTHCHECK --interval=2s --timeout=2s --start-period=65s --retries=5 \
  CMD test -s /run/openclaw/sshd-ready && kill -0 1

STOPSIGNAL SIGTERM
ENTRYPOINT ["/usr/local/bin/openclaw-sandbox-entrypoint"]
