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

"""Vertex AI route policy shared by every Python runtime surface.

Vertex AI routing is not supported. This module names the provider and
transport tokens that select it, so every caller rejects the same set.

Keep this module dependency-free: `multiverse` imports it directly, the CLI
imports it during bootstrap without pulling in the evaluation package, and the
slim images vendor it the same way they vendor `release.py`.

Matching is exact membership on the normalized token, never a substring, and
applies only to a provider/transport position. A provider id that merely
contains "vertex" is an ordinary custom provider: `google-vertex-compatible`
and `custom-vertex-proxy` get no Vertex catalog, SDK mode, ADC mount, or
project/location propagation, and they are not rejected either. An
opaque proxy can conceal any upstream behind a neutral name, so widening this
to a substring buys no safety and breaks legitimate custom providers.

The OpenClaw TypeScript set and the OpenCode catalog set are
spelling-normalized subsets of `VERTEX_PROVIDER_ALIASES`, so this
policy stays at least as strict as every non-Python runtime. Bump
`ROUTE_POLICY_VERSION` whenever the alias set changes.
"""

ROUTE_POLICY_VERSION = 1

VERTEX_PROVIDER_ALIASES = frozenset({
    "vertex",
    "vertex_ai",
    "vertex_ai_beta",
    "vertexai",
    "google_vertex",
    "google_vertex_ai",
    "google_vertex_anthropic",
    "anthropic_vertex",
})


def normalize_route_token(value) -> str:
  """Trim, lowercase, and fold `-` to `_` in one provider/transport token."""
  return str(value).strip().lower().replace("-", "_")


def is_vertex_provider(value) -> bool:
  """Return whether one provider/transport token names a Vertex AI route."""
  return normalize_route_token(value) in VERTEX_PROVIDER_ALIASES
