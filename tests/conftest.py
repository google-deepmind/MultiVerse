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

"""Supply the same explicit Hermes policy as a repository-owned launch."""

import json
import os

os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")


def pytest_configure(config):
  config._original_hermes_policy = os.environ.get(
      "MULTIVERSE_HERMES_MODEL_POLICY"
  )
  # Hermes-only image tests supply a fixed policy before Python starts. Keep
  # it without importing evaluation dependencies absent from that image.
  if config._original_hermes_policy is not None:
    return

  from multiverse.model_registry.harness_artifacts import build_hermes_policy

  os.environ["MULTIVERSE_HERMES_MODEL_POLICY"] = json.dumps(
      build_hermes_policy()
  )


def pytest_unconfigure(config):
  original = config._original_hermes_policy
  if original is None:
    os.environ.pop("MULTIVERSE_HERMES_MODEL_POLICY", None)
  else:
    os.environ["MULTIVERSE_HERMES_MODEL_POLICY"] = original
