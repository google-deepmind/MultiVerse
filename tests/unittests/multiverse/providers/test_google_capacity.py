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

"""Tests for multiverse.providers.google_capacity."""

from unittest.mock import MagicMock
from unittest.mock import patch

from multiverse.providers.google_capacity import bind_google_client_capacity


def test_google_model_calls_hold_capacity_without_changing_results():
  client = MagicMock()
  client.models.generate_content.return_value = "generated"
  client.models.embed_content.return_value = "embedded"
  capacity = MagicMock()
  capacity.return_value.__enter__.return_value = None
  capacity.return_value.__exit__.return_value = False

  with patch(
      "multiverse.providers.google_capacity.provider_capacity", capacity
  ):
    wrapped = bind_google_client_capacity(client)
    assert wrapped.models.generate_content(model="m") == "generated"
    assert wrapped.models.embed_content(model="e") == "embedded"

  assert capacity.call_count == 2
  client.models.generate_content.assert_called_once_with(model="m")
  client.models.embed_content.assert_called_once_with(model="e")
