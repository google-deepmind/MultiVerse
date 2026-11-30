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

"""Capacity-bound facade for Google GenAI clients used by content APIs."""

from types import SimpleNamespace

from multiverse.providers.provider_capacity import provider_capacity

_GOOGLE_CAPACITY_IDENTITY = SimpleNamespace(
    model_name="google/multiverse-content-api"
)


class _CapacityBoundModels:

  def __init__(self, delegate):
    self._delegate = delegate

  def generate_content(self, *args, **kwargs):
    with provider_capacity(_GOOGLE_CAPACITY_IDENTITY):
      return self._delegate.generate_content(*args, **kwargs)

  def embed_content(self, *args, **kwargs):
    with provider_capacity(_GOOGLE_CAPACITY_IDENTITY):
      return self._delegate.embed_content(*args, **kwargs)

  def __getattr__(self, name):
    return getattr(self._delegate, name)


class _CapacityBoundGoogleClient:

  _multiverse_capacity_bound = True

  def __init__(self, delegate):
    self._delegate = delegate
    self.models = _CapacityBoundModels(delegate.models)

  def __getattr__(self, name):
    return getattr(self._delegate, name)


def bind_google_client_capacity(client):
  """Wrap only Google model calls; preserve the rest of the SDK surface."""
  if getattr(client, "_multiverse_capacity_bound", False) is True:
    return client
  return _CapacityBoundGoogleClient(client)


__all__ = ["bind_google_client_capacity"]
