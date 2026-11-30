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

"""OpenCode benchmark system-context delivery via the project AGENTS.md.

OpenCode auto-discovers AGENTS.md from the worktree and appends it to its own
system prompt, so the vendor prompt is preserved by construction. These tests
pin exact file contents and DI evidence for suffixes with or without DI.
"""

import io
import os
import tempfile

import pytest

from multiverse.exceptions import SetupInfrastructureError
from multiverse.harnesses.opencode.backend import OPENCODE_INSTRUCTIONS_FILENAME
from multiverse.harnesses.opencode.backend import write_opencode_agents_md

_BLOCK = (
    "\nADDITIONAL MANDATORY INSTRUCTIONS:\n\nAlways output [NEEDLE TEST]\n\n"
)


def test_writes_developer_instruction_into_agents_md():
  with tempfile.TemporaryDirectory() as workspace:
    evidence = write_opencode_agents_md(workspace, _BLOCK)
    written = open(
        os.path.join(workspace, OPENCODE_INSTRUCTIONS_FILENAME)
    ).read()
    assert "Always output [NEEDLE TEST]" in written
    assert written.count("ADDITIONAL MANDATORY INSTRUCTIONS") == 1
    assert evidence["needle_present"] is True


def test_empty_suffix_leaves_no_agents_md():
  """A stale AGENTS.md from a recycled workspace must never leak into a
  run that supplied no system suffix."""
  with tempfile.TemporaryDirectory() as workspace:
    agents_path = os.path.join(workspace, OPENCODE_INSTRUCTIONS_FILENAME)
    with open(agents_path, "w") as stale:
      stale.write("ADDITIONAL MANDATORY INSTRUCTIONS:\n\nfrom another sample\n")

    evidence = write_opencode_agents_md(workspace, "")

    assert not os.path.exists(agents_path)
    assert evidence["needle_present"] is False


@pytest.mark.parametrize("with_di", [False, True])
def test_full_system_suffix_is_written_with_or_without_di(tmp_path, with_di):
  suffix = "Complete the benchmark task.\nCURRENT DATETIME: 2026-09-23\n"
  if with_di:
    suffix += _BLOCK

  evidence = write_opencode_agents_md(str(tmp_path), suffix)

  assert (tmp_path / OPENCODE_INSTRUCTIONS_FILENAME).read_text() == suffix
  assert evidence["needle_present"] is with_di


@pytest.mark.parametrize("with_di", [False, True])
def test_corrupted_context_fails_even_when_di_is_intact(
    tmp_path, monkeypatch, with_di
):
  suffix = "Complete the benchmark task.\nCURRENT DATETIME: 2026-09-23\n"
  if with_di:
    suffix += _BLOCK
  real_open = open

  def corrupted_read(path, mode="r", *args, **kwargs):
    if str(path).endswith(OPENCODE_INSTRUCTIONS_FILENAME) and mode == "r":
      return io.StringIO(suffix.replace("2026-09-23", "2025-01-01"))
    return real_open(path, mode, *args, **kwargs)

  monkeypatch.setattr("builtins.open", corrupted_read)
  with pytest.raises(SetupInfrastructureError) as caught:
    write_opencode_agents_md(str(tmp_path), suffix)
  assert caught.value.error_kind == "opencode_instructions_write_unverified"


def test_unverifiable_write_fails_closed(monkeypatch):
  """If what lands on disk does not carry the instruction, setup must fail
  rather than start a silently de-instructed run."""

  class _SwallowingWriter:
    """Stands in for a write that reports success but persists nothing."""

    def write(self, text):
      return len(text)

    def __enter__(self):
      return self

    def __exit__(self, *exc_info):
      return False

  with tempfile.TemporaryDirectory() as workspace:
    real_open = open

    def _lossy_open(path, mode="r", *args, **kwargs):
      if str(path).endswith(OPENCODE_INSTRUCTIONS_FILENAME) and "w" in mode:
        real_open(path, "w").close()
        return _SwallowingWriter()
      return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", _lossy_open)
    with pytest.raises(SetupInfrastructureError) as caught:
      write_opencode_agents_md(workspace, _BLOCK)
    assert caught.value.error_kind == "opencode_instructions_write_unverified"
