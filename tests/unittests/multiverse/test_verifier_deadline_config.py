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

"""Verifier deadline default and environment override bounds."""

import importlib

import pytest

import multiverse.config as config

_ENV = "MULTIVERSE_VERIFIER_DEADLINE_SECONDS"


@pytest.fixture
def reload_config(monkeypatch):
  def _reload(value=None):
    if value is None:
      monkeypatch.delenv(_ENV, raising=False)
    else:
      monkeypatch.setenv(_ENV, value)
    return importlib.reload(config).VERIFIER_DEADLINE_SECONDS

  yield _reload
  monkeypatch.delenv(_ENV, raising=False)
  importlib.reload(config)


def test_default_deadline_allows_rate_limited_verifier_retries(reload_config):
  # The default deadline accommodates rate-limit backoff during
  # concurrent verifier calls.
  assert reload_config() == 1800.0


def test_environment_override_is_honoured(reload_config):
  assert reload_config("900") == 900.0


@pytest.mark.parametrize("value", ["0", "1801", "not-a-number"])
def test_out_of_range_override_falls_back_to_default(reload_config, value):
  assert reload_config(value) == 1800.0
