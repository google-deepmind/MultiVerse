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

"""Deterministic process-global policy for MultiVerse's LiteLLM calls."""

import importlib
import os
from types import ModuleType

# LiteLLM's DEV default autoloads a cwd-relative .env during import. MultiVerse
# resolves one explicit credential snapshot instead, so import LiteLLM without
# that ambient side effect even in entry points that load this module early.
os.environ["LITELLM_MODE"] = "PRODUCTION"
# Without this, importing LiteLLM fetches its model map from GitHub and the
# upstream entries replace the pinned bundled map, so request behaviour could
# change without any change on our side. Use the pinned map only; registered
# models get their capabilities from the registry
# (register_declared_litellm_capabilities) and costs from our accounting.
# Child processes inherit the setting.
os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
litellm: ModuleType = importlib.import_module("litellm")

_UNSUPPORTED_LITELLM_ENV_NAMES = (
    "DEFAULT_ANTHROPIC_CHAT_MAX_TOKENS",
    "LITELLM_ANTHROPIC_DISABLE_URL_SUFFIX",
    "LITELLM_DROP_PARAMS",
    "LITELLM_MODIFY_PARAMS",
)


def enforce_litellm_request_policy() -> None:
  """Fail closed instead of mutating or silently dropping request fields."""
  # The Anthropic suffix toggle is read dynamically inside every completion;
  # clear the full unsupported ambient set here, not only during snapshot
  # installation. Keep PRODUCTION explicit so later LiteLLM submodule imports
  # cannot fall back to DEV dotenv autoloading.
  for name in _UNSUPPORTED_LITELLM_ENV_NAMES:
    os.environ.pop(name, None)
  os.environ["LITELLM_MODE"] = "PRODUCTION"
  litellm.litellm_mode = "PRODUCTION"
  litellm.modify_params = False
  litellm.drop_params = False


enforce_litellm_request_policy()
