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

"""Wall-clock times as they are written into result and run files.

Every time a run records is in UTC, so that files written on machines in
different time zones compare, and so that a change of the local clock (for
example at the end of daylight saving time) cannot reorder them.
"""

from datetime import datetime
from datetime import timezone
from typing import Optional


def utc_now() -> datetime:
  """Return the current time as an aware datetime in UTC."""
  return datetime.now(timezone.utc)


def utc_timestamp(moment: Optional[datetime] = None) -> str:
  """Return an ISO 8601 time in UTC, for example 2026-11-28T09:15:02.123456Z.

  `moment` defaults to now. A datetime without a time zone is read as local
  time, as `datetime.astimezone` does.
  """
  moment = utc_now() if moment is None else moment.astimezone(timezone.utc)
  return moment.isoformat().replace("+00:00", "Z")
