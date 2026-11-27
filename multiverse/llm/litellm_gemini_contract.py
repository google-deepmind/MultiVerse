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

"""Registry-driven Gemini request contract for LiteLLM.

LiteLLM chooses the Gemini 3 request shape -- ``thinkingLevel`` instead of a
``thinkingBudget``, thought-signature handling, the API version and its
sampling defaults -- by looking for ``"gemini-3"`` in the model name, and maps
``reasoning_effort`` to a level with further name checks. Under that rule a
release named otherwise (``gemini-4-argon``) silently falls back to the Gemini
2.5 shape (``thinkingBudget=4096``), and its requests fail.

The selected model's capabilities are declared in the registry, so they decide
the contract instead: every Google model declared ``supports_thinking`` uses
the Gemini 3 contract, its declared effort is sent as the thinking level, and
sampling parameters are omitted when it declares ``supports_sampling: false``.
Models are registered per process from the loaded configuration, so a config
that was never committed behaves the same as one that was.
"""

from __future__ import annotations

import threading

from multiverse.exceptions import UnscoredExecutionError

# Gemini thinking levels; other efforts keep LiteLLM's own mapping.
_THINKING_LEVELS = frozenset(("minimal", "low", "medium", "high"))
_SAMPLING_FIELDS = ("temperature", "topP", "topK", "top_p", "top_k")

_LOCK = threading.Lock()
# alias -> declared supports_sampling
_MODELS: dict[str, bool] = {}
_INSTALLED = False


def uses_gemini_thinking_contract(info) -> bool:
  """Whether the registry declares a Google model that thinks."""
  return (
      info is not None
      and getattr(info, "provider", None) == "google"
      and bool(getattr(info, "supports_thinking", False))
  )


def _aliases(model: str) -> set[str]:
  normalized = model.strip().lower()
  bare = normalized.rsplit("/", 1)[-1]
  return {normalized, bare, f"gemini/{bare}", f"models/{bare}"}


def _declared(model: object) -> bool | None:
  """The declared supports_sampling for a registered model, else None."""
  if not isinstance(model, str):
    return None
  for alias in _aliases(model):
    if alias in _MODELS:
      return _MODELS[alias]
  return None


def _drift(detail: str) -> UnscoredExecutionError:
  return UnscoredExecutionError(
      error_kind="litellm_gemini_contract_drift",
      phase="model_setup",
      detail=detail,
  )


def install_litellm_gemini_contract(model: str, info) -> None:
  """Apply the declared Gemini contract to LiteLLM requests for ``model``.

  A no-op for anything that is not a Google thinking model. Fails closed if
  the LiteLLM hooks this relies on are missing, rather than sending a request
  shape chosen by the model name.
  """
  if not uses_gemini_thinking_contract(info):
    return
  global _INSTALLED
  with _LOCK:
    for alias in _aliases(model) | _aliases(getattr(info, "name", "") or ""):
      _MODELS[alias] = bool(getattr(info, "supports_sampling", True))
    if _INSTALLED:
      return
    try:
      from litellm.llms.gemini.chat.transformation import GoogleAIStudioGeminiConfig
      from litellm.llms.vertex_ai.gemini.vertex_and_google_ai_studio_gemini import VertexGeminiConfig
    except Exception as error:
      raise _drift(
          "LiteLLM Gemini transformation modules cannot be imported"
      ) from error
    original_is_gemini_3 = getattr(
        VertexGeminiConfig, "_is_gemini_3_or_newer", None
    )
    original_map = getattr(
        GoogleAIStudioGeminiConfig, "map_openai_params", None
    )
    if not callable(original_is_gemini_3) or not callable(original_map):
      raise _drift("LiteLLM does not expose the Gemini 3 contract hooks")

    def is_gemini_3_or_newer(model: str) -> bool:
      return original_is_gemini_3(model) or _declared(model) is not None

    def map_openai_params(
        self, non_default_params, optional_params, model, drop_params
    ):
      mapped = original_map(
          self, non_default_params, optional_params, model, drop_params
      )
      supports_sampling = _declared(model)
      if supports_sampling is None:
        return mapped
      effort = str(non_default_params.get("reasoning_effort") or "").lower()
      if effort in _THINKING_LEVELS:
        # LiteLLM clamps medium to high for any Gemini 3 name without
        # "flash"; the declared effort was already validated by the registry.
        thinking = dict(mapped.get("thinkingConfig") or {})
        thinking.pop("thinkingBudget", None)
        thinking["thinkingLevel"] = effort
        thinking.setdefault("includeThoughts", True)
        mapped["thinkingConfig"] = thinking
      if not supports_sampling:
        # LiteLLM inserts temperature=1 for Gemini 3 even when none was sent.
        for name in _SAMPLING_FIELDS:
          mapped.pop(name, None)
      return mapped

    VertexGeminiConfig._is_gemini_3_or_newer = staticmethod(
        is_gemini_3_or_newer
    )
    GoogleAIStudioGeminiConfig.map_openai_params = map_openai_params
    _INSTALLED = True
