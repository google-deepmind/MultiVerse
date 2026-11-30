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

"""Tests for multiverse.tool_server.simulation_time."""

import os

from multiverse.tool_server.simulation_time import configure_simulation_local_datetime
from multiverse.tool_server.simulation_time import configure_simulation_local_datetime_value
from multiverse.tool_server.simulation_time import extract_simulation_local_datetime
from multiverse.tool_server.simulation_time import SIMULATION_LOCAL_DATETIME_ENV


def test_extracts_only_explicit_current_datetime_marker():
  context = (
      "unrelated 2020-01-01T00:00:00Z\n"
      "/// CURRENT DATETIME ///\n"
      "2026-02-22T05:46:00+13:00"
  )

  assert extract_simulation_local_datetime(context) == (
      "2026-02-22T05:46:00+13:00"
  )
  assert extract_simulation_local_datetime("2026-02-22T05:46:00+13:00") is None


def test_configure_clears_stale_value_for_missing_or_invalid_context(
    monkeypatch,
):
  monkeypatch.setenv(SIMULATION_LOCAL_DATETIME_ENV, "stale")

  assert (
      configure_simulation_local_datetime(
          "/// CURRENT DATETIME ///\nnot-a-datetime"
      )
      is None
  )
  assert SIMULATION_LOCAL_DATETIME_ENV not in os.environ


def test_extract_rejects_ambiguous_duplicate_markers():
  context = (
      "/// CURRENT DATETIME ///\n2026-02-22T05:46:00+13:00\n"
      "/// CURRENT DATETIME ///\n2026-02-22T05:47:00+13:00"
  )

  assert extract_simulation_local_datetime(context) is None


def test_extract_rejects_blank_line_after_marker():
  context = "/// CURRENT DATETIME ///\n\n2026-02-22T05:46:00+13:00"

  assert extract_simulation_local_datetime(context) is None


def test_configure_accepts_naive_iso_datetime(monkeypatch):
  monkeypatch.delenv(SIMULATION_LOCAL_DATETIME_ENV, raising=False)

  value = configure_simulation_local_datetime(
      "/// CURRENT DATETIME ///\n2026-02-22T05:46:00"
  )

  assert value == "2026-02-22T05:46:00"
  assert os.environ[SIMULATION_LOCAL_DATETIME_ENV] == value


def test_configure_accepts_projected_datetime_value(monkeypatch):
  monkeypatch.delenv(SIMULATION_LOCAL_DATETIME_ENV, raising=False)

  value = configure_simulation_local_datetime_value("2026-02-22T05:46:00+13:00")

  assert value == "2026-02-22T05:46:00+13:00"
  assert os.environ[SIMULATION_LOCAL_DATETIME_ENV] == value


def test_configure_rejects_invalid_projected_datetime_value(monkeypatch):
  monkeypatch.setenv(SIMULATION_LOCAL_DATETIME_ENV, "stale")

  assert configure_simulation_local_datetime_value("not-a-datetime") is None
  assert SIMULATION_LOCAL_DATETIME_ENV not in os.environ
