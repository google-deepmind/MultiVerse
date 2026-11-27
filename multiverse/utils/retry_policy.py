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

"""Centralized retry-policy constants for configurable retry paths.

Lives in its own module (no other imports) so it can be COPYed into the
hermes Docker image where the rest of `model_utils.py` (with its tooling
dependencies) wouldn't import. The hermes container's `multiverse_hermes_patches`
read from here to keep its `jittered_backoff` aligned with every other
harness's retry behaviour.

The orchestrator-side helpers and the in-container Hermes patch read these
names directly. OpenCode 1.14.48 exposes no attempt/backoff configuration, so
its repository-owned TypeScript source patch mirrors ATTEMPTS and CAP instead;
the retry-policy tests enforce parity and the Docker recipe digest-attests the
exact patch. Changing either mirrored value therefore requires updating both
this module and ``docker/patches/opencode/opencode-bounded-retry-terminal.patch``.
"""

# 10 attempts, exp base 2, init 1s, cap 30s, jitter factor 1.0.
RETRY_POLICY_ATTEMPTS = 10
RETRY_POLICY_INITIAL = 1.0
RETRY_POLICY_CAP = 30.0
RETRY_POLICY_BASE = 2.0
RETRY_POLICY_JITTER = 1.0
