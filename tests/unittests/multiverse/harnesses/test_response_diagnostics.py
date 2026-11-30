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

"""Tests for bounded harness response diagnostics."""

import json

from multiverse.harnesses.common.response_diagnostics import bounded_enum
from multiverse.harnesses.common.response_diagnostics import bounded_item_count
from multiverse.harnesses.common.response_diagnostics import bounded_type_counts
from multiverse.harnesses.common.response_diagnostics import MAX_RESPONSE_DIAGNOSTIC_ITEMS
from multiverse.harnesses.common.response_diagnostics import safe_member


def test_type_counts_have_a_fixed_schema_and_do_not_retain_unknown_values():
  secret_type = "secret-from-model-output"
  items = [
      {"type": "text"},
      {"type": "tool"},
      {"type": secret_type},
      {"type": {"secret": secret_type}},
  ] + [{"type": "text"}] * MAX_RESPONSE_DIAGNOSTIC_ITEMS

  result = bounded_type_counts(items, allowed_types=("text", "tool"))

  assert result == {
      "observed": MAX_RESPONSE_DIAGNOSTIC_ITEMS,
      "truncated": True,
      "types": {
          "text": MAX_RESPONSE_DIAGNOSTIC_ITEMS - 3,
          "tool": 1,
          "other": 2,
      },
  }
  assert secret_type not in json.dumps(result)


def test_item_count_is_bounded():
  observed, truncated = bounded_item_count(
      range(MAX_RESPONSE_DIAGNOSTIC_ITEMS + 10)
  )

  assert observed == MAX_RESPONSE_DIAGNOSTIC_ITEMS
  assert truncated is True


def test_unknown_enum_value_is_not_retained():
  secret_value = "provider-secret-in-unknown-finish-value"

  assert bounded_enum("stop", ("stop", "length")) == "stop"
  assert bounded_enum(secret_value, ("stop", "length")) == "other"
  assert secret_value not in json.dumps(
      {"finish": bounded_enum(secret_value, ("stop", "length"))}
  )


def test_member_access_failure_is_diagnostics_only():

  class RaisingValue:

    @property
    def type(self):
      raise RuntimeError("must not escape")

  assert safe_member(RaisingValue(), "type") is None
