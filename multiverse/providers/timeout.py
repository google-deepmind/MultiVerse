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

"""Request timeout for language model clients."""

import os

from multiverse.config import LLM_CALL_TIMEOUT_SECONDS

_DEFAULT_TIMEOUT_SECONDS = LLM_CALL_TIMEOUT_SECONDS
_MIN_TIMEOUT_SECONDS = 1
_MAX_TIMEOUT_SECONDS = 3600

LLM_REQUEST_TIMEOUT_OPENAI = "LLM_REQUEST_TIMEOUT_OPENAI"
LLM_REQUEST_TIMEOUT_ANTHROPIC = "LLM_REQUEST_TIMEOUT_ANTHROPIC"
LLM_REQUEST_TIMEOUT_GEMINI = "LLM_REQUEST_TIMEOUT_GEMINI"
LLM_REQUEST_TIMEOUT_OPENROUTER = "LLM_REQUEST_TIMEOUT_OPENROUTER"
LLM_REQUEST_TIMEOUT_LITELLM = "LLM_REQUEST_TIMEOUT_LITELLM"


def get_client_timeout(env_var: str) -> float:
  """Get timeout in seconds for an LLM client.

  Reads the provider-specific env var (e.g. LLM_REQUEST_TIMEOUT_OPENAI).
  Falls back to _DEFAULT_TIMEOUT_SECONDS, the limit on one model request of
  the run (config.LLM_CALL_TIMEOUT_SECONDS), if not set, not parseable as a
  number, or outside the allowed range [1, 3600].
  """
  val = os.environ.get(env_var)
  if val:
    try:
      timeout = float(val)
    except (ValueError, OverflowError):
      return _DEFAULT_TIMEOUT_SECONDS
    if _MIN_TIMEOUT_SECONDS <= timeout <= _MAX_TIMEOUT_SECONDS:
      return timeout
  return _DEFAULT_TIMEOUT_SECONDS
