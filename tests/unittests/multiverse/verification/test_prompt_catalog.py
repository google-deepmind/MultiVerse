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

"""Prompt-byte contracts for behavior-neutral verifier refactors."""

import hashlib

from multiverse.verification import prompts


def _sha256(value: str) -> str:
  return hashlib.sha256(value.encode()).hexdigest()


def test_active_verifier_prompt_bytes_are_unchanged():
  expected = {
      "DATABASE_STATE_VERIFIER_PROMPT": (
          "04f851c4a3073f93aaa811d67733e97568bc1fc28bd5bfa4b935f52a6c051fcf"
      ),
      "FINAL_RESPONSE_VERIFIER_PROMPT": (
          "20e99bfa5238bfb8b7bd50dc72cd467440333b84fbb51f59ba4021fec2c13cae"
      ),
      "INSTRUCTION_FOLLOWING_VERIFIER_PROMPT": (
          "d80f6a85401c9c80c25c29c4ebd419b0640fa8b99360abc78e43ffc0fdab5fd9"
      ),
  }

  assert {
      name: _sha256(getattr(prompts, name)) for name in expected
  } == expected
