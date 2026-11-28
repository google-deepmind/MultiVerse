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

"""Resolve a self-hosted action model without borrowing another provider's route."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field
import os
from typing import TYPE_CHECKING

from multiverse.credentials.rotation import credential_pool_fingerprint
from multiverse.credentials.rotation import resolve_api_keys
from multiverse.credentials.views import resolve_vllm_api_base
from multiverse.credentials.views import validate_vllm_base
from multiverse.model_registry.model_config import get_model_api_key
from multiverse.model_registry.model_config import get_model_configuration
from multiverse.model_registry.model_config import ModelInfo

if TYPE_CHECKING:
  from multiverse.credentials.views import CredentialSnapshot


VLLM_HARNESS_KEY_ENV = "MULTIVERSE_HARNESS_VLLM_API_KEY"


@dataclass(frozen=True)
class VllmHarnessRoute:
  model: ModelInfo
  api_base: str
  api_key: str = field(repr=False)
  credential_pool_id: str = ""


def resolve_vllm_harness_route(
    action_model: str,
    *,
    model_info: ModelInfo | None = None,
    credential_snapshot: CredentialSnapshot | None = None,
    provider_environment: Mapping[str, str] | None = None,
) -> VllmHarnessRoute | None:
  """Use the selected model's frozen endpoint and credential, or fail closed.

  A keyless server of the user still needs a nonempty placeholder for native
  SDKs. Its address is the one the run was started with (`--vllm_host`,
  `--vllm_port`), validated before use. Hosted routes always require their
  selected credential and a loopback address. Generic OPENAI_* settings are
  deliberately absent from this resolution.
  """
  info = model_info or get_model_configuration(action_model)
  if info.transport != "vllm":
    return None
  if credential_snapshot is not None:
    base = credential_snapshot.api_base_for_model(action_model)
    key = credential_snapshot.primary_key_for_model(action_model)
    keys = list(credential_snapshot.key_pool_for_model(action_model))
  elif provider_environment is not None:
    base = provider_environment.get(info.api_base_env or "", "")
    key = provider_environment.get(info.api_key_env, "")
    pool = provider_environment.get(info.api_key_env + "S", "")
    keys = [
        value.strip() for value in (pool or key).split(",") if value.strip()
    ]
    key = keys[0] if keys else ""
  else:
    key = get_model_api_key(action_model) or ""
    base = os.environ.get(info.api_base_env or "", "")
    keys = resolve_api_keys(info.api_key_env)
  # One rule for every source: an unset local endpoint is the default one.
  base = resolve_vllm_api_base(info.vllm_profile, info.api_base_env, base)
  validate_vllm_base(base, info.vllm_profile)
  if not key and info.vllm_profile == "hosted":
    raise ValueError(
        "the selected hosted vLLM action model requires an API key"
    )
  return VllmHarnessRoute(
      info,
      base.rstrip("/"),
      key or "local-vllm-keyless",
      credential_pool_fingerprint(keys),
  )
