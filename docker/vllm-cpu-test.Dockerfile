# check=skip=InvalidDefaultArgInFrom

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

# This image exists only for the explicit CPU Docker release gate. The caller
# must supply an already-local immutable image ID; there is deliberately no
# mutable or network-resolved default.
ARG CPU_TEST_BASE_IMAGE
FROM ${CPU_TEST_BASE_IMAGE}

ARG CPU_TEST_NONCE
ARG CPU_TEST_UID
ARG CPU_TEST_GID
LABEL org.multiverse.vllm.cpu-test-nonce="${CPU_TEST_NONCE}"

COPY --chmod=0444 multiverse/__init__.py \
  /opt/multiverse/multiverse/__init__.py
COPY --chmod=0444 multiverse/vllm_deployment/__init__.py \
  /opt/multiverse/multiverse/vllm_deployment/__init__.py
COPY --chmod=0444 multiverse/vllm_deployment/inference_guard.py \
  /opt/multiverse/multiverse/vllm_deployment/inference_guard.py
COPY --chmod=0444 tools/vllm/cpu_dummy_server.py \
  /opt/multiverse/cpu_dummy_server.py
COPY --chown=${CPU_TEST_UID}:${CPU_TEST_GID} --chmod=0644 \
  tools/vllm/cpu_dummy_server.py /opt/multiverse/rootfs-write-probe

ENV PYTHONDONTWRITEBYTECODE=1

# BuildKit applies COPY --chmod to destination directories it creates. Restore
# traversal explicitly while retaining the copied Python sources as 0444.
RUN ["chmod", "0755", "/opt/multiverse", "/opt/multiverse/multiverse", "/opt/multiverse/multiverse/vllm_deployment"]

ENTRYPOINT ["python3", "-B", "/opt/multiverse/cpu_dummy_server.py"]
