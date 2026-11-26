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

"""Native-trace reconciliation logs a reason for every refusal path.
Include the offending ID where available while preserving the returned
reconciliation result."""

import pytest

from multiverse.harnesses.common.trace_reconcile import reconcile_native_turns_with_trusted_calls


def _reconcile(turns, calls, results, request_args=None, harness="openhands"):
  return reconcile_native_turns_with_trusted_calls(
      turns, calls, results, request_args or {}, harness=harness
  )


def test_duplicate_native_id_refusal_names_the_id(capsys):
  turns = [
      {"calls": [{"id": "dup", "name": "a", "args": {}}]},
      {"calls": [{"id": "dup", "name": "b", "args": {}}]},
  ]
  result = _reconcile(turns, [], [])
  assert result is None
  out = capsys.readouterr().out
  assert "duplicate native call id" in out
  assert "dup" in out


def test_malformed_native_turn_refusal_is_logged(capsys):
  result = _reconcile([{"calls": "not-a-list"}], [], [])
  assert result is None
  assert "native turn calls is not a list" in capsys.readouterr().out


def _turn(calls):
  # Native turns carry a paired result per call (protocol requirement); the
  # reconciler overwrites it with the trusted response when matched.
  return {"calls": [{**c, "result": ""} for c in calls]}


def test_missing_trusted_call_refusal_names_the_calls(capsys):
  # A trusted call that the native trace never represents (argument drift):
  # native args differ, so it stays unmatched and reconciliation refuses.
  turns = [_turn([{"id": "n1", "name": "send", "args": {"x": 1}}])]
  calls = [{"id": "c1", "name": "send", "args": {"x": 2}}]
  results = [{"id": "c1", "response": "ok"}]
  result = _reconcile(turns, calls, results)
  assert result is None
  out = capsys.readouterr().out
  assert "omitted 1 trusted call" in out
  assert "send" in out


def test_successful_reconciliation_still_returns_turns(capsys):
  turns = [_turn([{"id": "n1", "name": "send", "args": {"x": 1}}])]
  calls = [{"id": "c1", "name": "send", "args": {"x": 1}}]
  results = [{"id": "c1", "response": "trusted-response"}]
  result = _reconcile(turns, calls, results)
  assert result is not None
  assert result[0]["calls"][0]["result"] == "trusted-response"
  assert "refused" not in capsys.readouterr().out
