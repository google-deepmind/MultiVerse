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

"""Tests for multiverse.harnesses.hermes.dispatch_admission."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os

import pytest

from multiverse.harnesses.hermes import dispatch_admission


def _configure(monkeypatch, tmp_path):
  path = tmp_path / "admissions.jsonl"
  path.touch(mode=0o600)
  os.chmod(path, 0o600)
  monkeypatch.setenv(dispatch_admission.PATH_ENV, str(path))
  monkeypatch.setenv(dispatch_admission.NONCE_ENV, "trusted-nonce")
  return path


def test_canonical_digest_round_trip_pins_nasty_json():
  arguments = {
      "unicode": "snowman ☃ and emoji 🚀",
      "control": 'line\nquote"slash\\tab\t',
      "numbers": [0, -0.0, 1, 1.25, 1e100],
      "nested": {"z": None, "a": [True, False, {"b": 2, "a": 1}]},
  }
  encoded = json.dumps(
      arguments,
      sort_keys=True,
      separators=(",", ":"),
      ensure_ascii=False,
      allow_nan=False,
  )
  decoded = json.loads(encoded)
  assert dispatch_admission.canonical_args_sha256(arguments) == (
      dispatch_admission.canonical_args_sha256(decoded)
  )


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf")])
def test_non_finite_arguments_fail_closed(value):
  with pytest.raises(RuntimeError, match="not canonical JSON"):
    dispatch_admission.canonical_args_sha256({"value": value})


def test_writer_and_validator_share_one_record_contract(monkeypatch, tmp_path):
  path = _configure(monkeypatch, tmp_path)
  source_digest = dispatch_admission.canonical_args_sha256({"count": "20"})
  dispatch_admission.write_dispatch_admission(
      "mcp_multiverse_lookup",
      {"count": 20},
      source_args_sha256=source_digest,
      tool_call_id="provider-call-1",
      session_id="compression-child",
  )

  candidate = json.loads(path.read_text())
  record = dispatch_admission.validate_record(
      candidate, expected_nonce="trusted-nonce"
  )
  assert record is not None
  assert record["name"] == "lookup"
  assert record["source_args_sha256"] == source_digest
  assert record["dispatch_args_sha256"] == (
      dispatch_admission.canonical_args_sha256({"count": 20})
  )


def test_unsafe_file_prevents_admission(monkeypatch, tmp_path):
  path = _configure(monkeypatch, tmp_path)
  os.chmod(path, 0o644)
  with pytest.raises(RuntimeError, match="unsafe Hermes"):
    dispatch_admission.write_dispatch_admission(
        "mcp_multiverse_lookup",
        {},
        source_args_sha256=dispatch_admission.canonical_args_sha256({}),
        tool_call_id="provider-call-1",
        session_id="root",
    )
  assert path.read_bytes() == b""


def test_concurrent_records_are_complete_and_distinct(monkeypatch, tmp_path):
  path = _configure(monkeypatch, tmp_path)
  source_digest = dispatch_admission.canonical_args_sha256({})

  def write(index):
    dispatch_admission.write_dispatch_admission(
        "mcp_multiverse_lookup",
        {"index": index},
        source_args_sha256=source_digest,
        tool_call_id=f"provider-call-{index}",
        session_id="root",
    )

  with ThreadPoolExecutor(max_workers=8) as pool:
    list(pool.map(write, range(40)))

  records = [json.loads(line) for line in path.read_text().splitlines()]
  assert len(records) == 40
  assert {record["native_call_id"] for record in records} == {
      f"provider-call-{index}" for index in range(40)
  }
  assert all(
      dispatch_admission.validate_record(record, expected_nonce="trusted-nonce")
      is not None
      for record in records
  )


def test_unmanaged_or_non_multiverse_dispatch_is_inert(monkeypatch):
  monkeypatch.delenv(dispatch_admission.PATH_ENV, raising=False)
  monkeypatch.delenv(dispatch_admission.NONCE_ENV, raising=False)
  dispatch_admission.write_dispatch_admission(
      "mcp_multiverse_lookup",
      {},
      source_args_sha256=dispatch_admission.canonical_args_sha256({}),
      tool_call_id="call",
      session_id="session",
  )
  dispatch_admission.write_dispatch_admission(
      "ordinary_tool",
      {},
      source_args_sha256="not-used",
      tool_call_id=None,
      session_id=None,
  )
