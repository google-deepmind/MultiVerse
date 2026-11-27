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

"""Environment settings and checks that reject Vertex AI routing."""

import os
from pathlib import Path

from dotenv import dotenv_values

# Vertex AI routing is not supported. A selector set to anything other than an
# empty or false value is rejected. The runtime setting names below are
# scrubbed from the child processes and containers that a run starts, and are
# rejected as a model's key or base variable.
VERTEX_SELECTOR_NAMES = (
    "GEMINI_USE_VERTEX",
    "GOOGLE_GENAI_USE_VERTEXAI",
    "ANTHROPIC_VERTEX_USE_GCP_METADATA",
)
VERTEX_RUNTIME_SETTING_NAMES = (
    *VERTEX_SELECTOR_NAMES,
    "ANTHROPIC_VERTEX_PROJECT_ID",
    "CLOUD_ML_REGION",
    "GCLOUD_PROJECT",
    "GOOGLE_CLOUD_API_KEY",
    "GOOGLE_CLOUD_PROJECT",
    "GOOGLE_CLOUD_PROJECT_ID",
    "GOOGLE_CLOUD_LOCATION",
    "GOOGLE_VERTEX_PROJECT",
    "GOOGLE_VERTEX_LOCATION",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "VERTEXAI_API_BASE",
    "VERTEXAI_CREDENTIALS",
    "VERTEXAI_LOCATION",
    "VERTEXAI_PROJECT",
    "VERTEX_API_BASE",
    "VERTEX_CREDENTIALS",
    "VERTEX_LOCATION",
    "VERTEX_PROJECT",
    "DEFAULT_VERTEXAI_LOCATION",
    "DEFAULT_VERTEXAI_PROJECT",
)
# `docker run` arguments that blank every Vertex AI setting name, so a
# container cannot inherit Vertex routing or GCP credential state from its env
# file.
VERTEX_SCRUB_ENV_ARGS = tuple(
    argument
    for name in VERTEX_RUNTIME_SETTING_NAMES
    for argument in ("-e", f"{name}=")
)
VLLM_UPSTREAM_KEY_NAMES = ("HOSTED_VLLM_API_KEY", "LOCAL_VLLM_API_KEY")


def vllm_upstream_key_names(selected_key_name: str | None) -> tuple[str, ...]:
  """Upstream vLLM key variables (single and pooled) a relayed runtime omits.

  Covers the standard names and the selected model's own key variable, which
  a models.json record may rename.
  """
  names = set(VLLM_UPSTREAM_KEY_NAMES)
  if selected_key_name:
    names.add(selected_key_name)
  return tuple(
      key_name for name in sorted(names) for key_name in (name, name + "S")
  )


_FALSE_ENV_VALUES = frozenset({"", "0", "false", "no", "off"})


class VertexRoutingUnsupportedError(ValueError):
  """Runtime or model configuration selects Vertex AI, which is unsupported."""


def require_vertex_disabled(value_for_name) -> None:
  """Reject a request to route a model through Vertex AI.

  An unset, empty or explicit false selector value is accepted. Every truthy
  or malformed non-empty value fails closed, so a run is never moved to the
  public Gemini API without the user being told.
  """
  for name in VERTEX_SELECTOR_NAMES:
    raw_value = value_for_name(name)
    value = str(raw_value or "").strip().lower()
    if value in _FALSE_ENV_VALUES:
      continue
    raise VertexRoutingUnsupportedError(
        f"{name}: Vertex AI routing is unsupported; remove it and configure"
        " GEMINI_API_KEY for the public Gemini API"
    )


def require_vertex_disabled_in_env_file(
    path: str | os.PathLike[str],
) -> None:
  """Validate one runtime env file without loading it into ``EnvConfig``."""
  source = Path(path).expanduser()
  file_values = dotenv_values(source) if source.is_file() else {}

  def read(name: str) -> str | None:
    if name in file_values:
      value = file_values.get(name)
      return None if value is None else str(value)
    return os.environ.get(name)

  require_vertex_disabled(read)


class EnvConfig:
  GEMINI_API_KEY: str | None = None
  ANTHROPIC_API_KEY: str | None = None
  OPENAI_API_KEY: str | None = None
  OPENROUTER_API_KEY: str | None = None
  # Multi-key pools for rotation (comma-separated). Optional: when set they
  # take precedence over the corresponding single-key var; when unset the
  # singular *_API_KEY is used as a pool of one. See
  # credentials.rotation.resolve_api_keys.
  GEMINI_API_KEYS: str | None = None
  ANTHROPIC_API_KEYS: str | None = None
  OPENAI_API_KEYS: str | None = None
  OPENROUTER_API_KEYS: str | None = None
  KEY_ROTATION_COOLDOWN_SECONDS: str | None = None
  LOG_LEVEL: str = "INFO"

  @staticmethod
  def load(env_path: Path) -> None:
    """
    Load environment variables from a .env file (if present) or from
    the process environment.

    Args:
        env_path (Path): Path to the .env file.
    """
    # Once the benchmark runner installs a credential snapshot, every later load in the
    # host-side evaluator must read only that immutable mapping.  In
    # particular, do not fall back to a newly edited .env or os.environ.
    try:
      from multiverse.credentials.views import get_active_credential_snapshot

      snapshot = get_active_credential_snapshot()
    except ImportError:
      snapshot = None

    if snapshot is not None:
      env_dict = snapshot.environment
    elif env_path.exists():
      env_dict = dotenv_values(env_path)
    else:
      env_dict = {}

    def _get(key: str, default: str | None = None) -> str | None:
      """Return value from .env file, falling back to os.environ."""
      if snapshot is not None:
        return env_dict.get(key, default)
      if key in env_dict:
        return env_dict.get(key)
      return os.environ.get(key, default)

    # Loading configuration must not mutate this process; each provider
    # client pins its own transport instead.
    require_vertex_disabled(_get)

    EnvConfig.GEMINI_API_KEY = _get("GEMINI_API_KEY")
    EnvConfig.ANTHROPIC_API_KEY = _get("ANTHROPIC_API_KEY")
    EnvConfig.OPENAI_API_KEY = _get("OPENAI_API_KEY")
    EnvConfig.OPENROUTER_API_KEY = _get("OPENROUTER_API_KEY")
    # Optional rotation pools (comma-separated). Absent → singular key used.
    EnvConfig.GEMINI_API_KEYS = _get("GEMINI_API_KEYS")
    EnvConfig.ANTHROPIC_API_KEYS = _get("ANTHROPIC_API_KEYS")
    EnvConfig.OPENAI_API_KEYS = _get("OPENAI_API_KEYS")
    EnvConfig.OPENROUTER_API_KEYS = _get("OPENROUTER_API_KEYS")
    EnvConfig.KEY_ROTATION_COOLDOWN_SECONDS = _get(
        "KEY_ROTATION_COOLDOWN_SECONDS"
    )
    EnvConfig.LOG_LEVEL = _get("LOG_LEVEL", EnvConfig.LOG_LEVEL)
