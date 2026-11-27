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

"""JSON encoder that handles datetime / FakeDatetime.

Stdlib json offers no per-class registration hook (no pickle.dispatch_table
analogue, no __json__ protocol), so we subclass JSONEncoder. freezegun replaces
datetime constructors with FakeDatetime instances under the hood;
isinstance(o, datetime) catches both via inheritance.

Usage:
    import json
    from multiverse.utils.json_safe import DatetimeAwareJSONEncoder
    json.dump(obj, f, cls=DatetimeAwareJSONEncoder)
"""

from datetime import date
from datetime import datetime
from json import JSONEncoder


class DatetimeAwareJSONEncoder(JSONEncoder):

  def default(self, o):
    if isinstance(o, (datetime, date)):
      return o.isoformat()
    return super().default(o)
