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

"""OpenClaw benchmark suffix and DI placement at the gateway boundary."""

import pytest

from multiverse.exceptions import HarnessSecurityError
from multiverse.harnesses.openclaw.runtime import _build_openclaw_messages

_CONTEXT = "Complete the benchmark task.\nCURRENT DATETIME: 2026-09-23\n"
_DI = "\nADDITIONAL MANDATORY INSTRUCTIONS:\nFollow [NEEDLE].\n"


@pytest.mark.parametrize("with_di", [False, True])
def test_complete_system_suffix_and_new_user_turn_are_preserved(with_di):
  suffix = _CONTEXT + (_DI if with_di else "")
  assert _build_openclaw_messages("  Send an email.\n", suffix) == [
      {"role": "system", "content": suffix},
      {"role": "user", "content": "  Send an email.\n"},
  ]


def test_user_di_is_allowed_when_system_suffix_has_none():
  prompt = _DI + "\nSend an email."
  assert _build_openclaw_messages(prompt, _CONTEXT) == [
      {"role": "system", "content": _CONTEXT},
      {"role": "user", "content": prompt},
  ]


def test_user_di_is_rejected_when_system_suffix_also_carries_di():
  with pytest.raises(HarnessSecurityError) as caught:
    _build_openclaw_messages(_DI + "\nSend an email.", _CONTEXT + _DI)
  assert (
      caught.value.diagnostic_record()["evidence"]["status"]
      == "leaked_into_user_turn"
  )


def test_duplicated_system_di_is_rejected():
  with pytest.raises(HarnessSecurityError) as caught:
    _build_openclaw_messages("Send an email.", _CONTEXT + _DI + _DI)
  assert caught.value.diagnostic_record()["evidence"]["observed_count"] == 2
