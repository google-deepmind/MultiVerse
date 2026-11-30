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

"""Tests for multiverse.harnesses.openclaw.generate_skills."""

from multiverse.harnesses.openclaw.generate_skills import generate_skill_md


def test_generated_skill_explains_confined_file_handoff():
  skill = generate_skill_md("http://multiverse-rest-gate:8080")
  prose = " ".join(skill.split())

  assert "/tmp/multiverse-agent-files" in skill
  assert "/tmp/multiverse-agent-files/report.txt" in skill
  assert '"file_path":"/tmp/multiverse-agent-files/report.txt"' in skill
  assert "different from your normal shell working directory" in prose
  assert "python" not in prose.lower()
  assert "node" not in prose.lower()


def test_generated_skill_uses_bounded_whole_toolset_discovery():
  skill = generate_skill_md("http://multiverse-rest-gate:8080", "whole-toolset")

  assert "/discover/<toolset>" in skill
  assert "/discover/contacts" in skill
  assert "/discover/<toolset>/<tool_name>" not in skill
  assert "Fetch a toolset once and reuse that catalog" in skill


def test_generated_skill_falls_back_to_exact_tool_discovery():
  skill = generate_skill_md("http://multiverse-rest-gate:8080")

  assert "/discover/<toolset>/<tool_name>" in skill
  assert "/discover/contacts/list_contacts" in skill
  assert "Inspect only the tools you need" in skill


def test_generated_skill_rejects_unknown_discovery_mode():
  try:
    generate_skill_md("http://multiverse-rest-gate:8080", "unknown")
  except ValueError as error:
    assert "unsupported OpenClaw discovery mode" in str(error)
  else:
    raise AssertionError("unknown discovery mode was accepted")
