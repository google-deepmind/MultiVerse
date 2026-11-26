# syntax=docker/dockerfile:1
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

# The missing default below is intentional: every build must supply the exact
# immutable, GPU-certified base image digest.
# The build must supply an immutable name@sha256:<digest> reference selected
# and GPU-certified by the operator.  There is deliberately no mutable default.
ARG VLLM_BASE_IMAGE
FROM ${VLLM_BASE_IMAGE}

# The controller bind-mounts an owner-only cache here and then runs the process
# as an explicit non-root numeric UID.  HOME/XDG/HF/vLLM/Triton cache variables
# and the working directory are fixed to this mount in the inspected runtime
# contract; no account or writable path from the mutable host environment is
# assumed.
RUN mkdir -p /var/cache/multiverse-vllm \
  && chmod 0755 /var/cache/multiverse-vllm

# Keep the middleware at the same import path used by the controller's
# server-owned vLLM argv.  The upstream vLLM image already contains Python and
# the ASGI stack; this image performs no runtime or build-time package install.
COPY --chmod=0444 multiverse/__init__.py /opt/multiverse/multiverse/__init__.py
COPY --chmod=0444 multiverse/vllm_deployment/__init__.py \
  /opt/multiverse/multiverse/vllm_deployment/__init__.py
COPY --chmod=0444 multiverse/vllm_deployment/inference_guard.py \
  /opt/multiverse/multiverse/vllm_deployment/inference_guard.py

ENV PYTHONPATH=/opt/multiverse
