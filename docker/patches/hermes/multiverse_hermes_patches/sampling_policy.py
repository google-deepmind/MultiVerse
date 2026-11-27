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

"""Send the registry temperature, or no sampling, on every Hermes request.

Hermes 0.15.1 chooses sampling from model names and routes: Kimi names omit
temperature, Arcee names are pinned to 0.5, manual-thinking Claude gets
temperature=1, and most routes send none. The registry owns this instead. The
launcher writes ``model_sampling = {<model>: <temperature or null>}`` for the
selected model into the runtime model policy (``build_hermes_policy``); null
means the model accepts no sampling parameters.

Two hooks cover every request for that model:
  - ``agent.chat_completion_helpers.build_api_kwargs`` builds every action
    request (chat completions, Anthropic Messages, Codex Responses). The
    wrapper sets exactly the declared temperature and drops top_p/top_k, or
    drops all three for a no-sampling model.
  - ``agent.auxiliary_client._fixed_temperature_for_model`` is Hermes's own
    per-model temperature directive, consulted by every auxiliary call
    (compression included) and by the iteration-limit summary. The wrapper
    returns the declared temperature, or OMIT_TEMPERATURE.
Other models (for example a different auxiliary model) keep Hermes's
behavior.

Fails closed: if either pinned function is missing, startup raises
SystemExit (site.py only warns about ordinary .pth exceptions). backend.py's
image attestation checks the installed flags.

Idempotent. Installed at Python startup via ``multiverse_hermes_patches.pth``.
"""

from __future__ import annotations

import functools

from . import model_policy

_SAMPLING_KEYS = ("temperature", "top_p", "top_k")


def apply_declared_sampling(model: object, kwargs: dict) -> dict:
  """Rewrite one request's sampling to the selected model's declaration."""
  declared, temperature = model_policy.model_sampling(str(model or ""))
  if not declared or not isinstance(kwargs, dict):
    return kwargs
  extra_body = kwargs.get("extra_body")
  for key in _SAMPLING_KEYS:
    kwargs.pop(key, None)
    if isinstance(extra_body, dict):
      extra_body.pop(key, None)
  if temperature is not None:
    kwargs["temperature"] = temperature
  return kwargs


def install() -> None:
  try:
    import agent.auxiliary_client as _aux
    import agent.chat_completion_helpers as _helpers
  except ImportError:
    return
  if getattr(_helpers, "_multiverse_sampling_policy_installed", False):
    return
  build = getattr(_helpers, "build_api_kwargs", None)
  fixed = getattr(_aux, "_fixed_temperature_for_model", None)
  omit = getattr(_aux, "OMIT_TEMPERATURE", None)
  if build is None or fixed is None or omit is None:
    raise SystemExit(
        "[hermes-patch] pinned Hermes lost build_api_kwargs or"
        " _fixed_temperature_for_model; review"
        " multiverse_hermes_patches/sampling_policy.py"
    )

  @functools.wraps(build)
  def _build_api_kwargs(agent, api_messages):
    return apply_declared_sampling(
        getattr(agent, "model", ""), build(agent, api_messages)
    )

  @functools.wraps(fixed)
  def _fixed_temperature_for_model(model, base_url=None):
    declared, temperature = model_policy.model_sampling(str(model or ""))
    if not declared:
      return fixed(model, base_url)
    return omit if temperature is None else temperature

  _helpers.build_api_kwargs = _build_api_kwargs
  _aux._fixed_temperature_for_model = _fixed_temperature_for_model
  _helpers._multiverse_sampling_policy_installed = True
  _aux._multiverse_sampling_policy_installed = True


install()
