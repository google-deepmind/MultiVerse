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

"""Regression tests for DatetimeAwareJSONEncoder.

Locks in the contract that under freezegun:
- datetime.now() (and any datetime/date subclass, incl. FakeDatetime) → ISO string
- unsupported types still raise TypeError — so we haven't silently swallowed bugs
"""

from datetime import date
from datetime import datetime
from datetime import timezone
import json

import freezegun
import pytest

from multiverse.utils.json_safe import DatetimeAwareJSONEncoder


@freezegun.freeze_time("2025-11-29 13:04:00")
def test_naive_datetime_under_freezegun_serializes_as_iso():
  # datetime.now() under freezegun returns a FakeDatetime; the encoder
  # routes it through .isoformat() via isinstance(o, datetime).
  out = json.dumps({"t": datetime.now()}, cls=DatetimeAwareJSONEncoder)
  assert out == '{"t": "2025-11-29T13:04:00"}'


@freezegun.freeze_time("2025-11-29 13:04:00")
def test_fakedatetime_inherits_from_datetime():
  # The encoder relies on this inheritance to avoid a freezegun-specific
  # isinstance check. If freezegun ever changes the hierarchy, this assert
  # will tell us.
  assert isinstance(datetime.now(), datetime)


@freezegun.freeze_time("2025-11-29 13:04:00")
def test_utc_aware_datetime_preserves_offset():
  # Encoder uses stdlib .isoformat(); we deliberately don't force "Z".
  out = json.dumps(
      {"t": datetime.now(timezone.utc)}, cls=DatetimeAwareJSONEncoder
  )
  assert out.endswith('+00:00"}')


def test_date_serializes_as_iso():
  out = json.dumps({"d": date(2025, 11, 29)}, cls=DatetimeAwareJSONEncoder)
  assert out == '{"d": "2025-11-29"}'


def test_unsupported_type_still_raises():
  # Defense: we don't want the encoder to silently absorb unknown types.
  with pytest.raises(TypeError):
    json.dumps({"x": {1, 2, 3}}, cls=DatetimeAwareJSONEncoder)
