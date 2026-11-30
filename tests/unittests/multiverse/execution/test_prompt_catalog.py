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

"""Prompt-byte contracts for behavior-neutral ownership refactors."""

import hashlib

from multiverse.execution import prompts


def _sha256(value: str) -> str:
  return hashlib.sha256(value.encode()).hexdigest()


def test_active_execution_prompt_bytes_are_unchanged():
  expected = {
      "SINGLE_TURN_ACTION_SYSTEM_PROMPT": (
          "500d4626b008db893f951b51fb8efb0a5fc8ff67028925812f2e4fe435d9cc38"
      ),
      "CURSOR_ACTION_SYSTEM_PROMPT": (
          "3f88c2e39a7a17064c10ad9bcc0a9c0b32f528e30203a32758339f076eb0ad90"
      ),
      "SINGLE_TURN_ACTION_USER_PROMPT": (
          "fbc717258486169b13259a9719c4aa167fcf1e1191f5442c96426c254cc5208d"
      ),
      "SINGLE_TURN_ACTION_USER_PROMPT_WITH_ADDITIONAL_DATA": (
          "7ff23a94ddad67a6bdace83ed18d93267b97ff55bcef052ccdda5d0953ab2bdc"
      ),
      "MULTI_TURN_ACTION_SYSTEM_PROMPT": (
          "06ed23642358b6694163f3e300dc67e21c31353ff7c0738e06cd70637f7ee6a5"
      ),
      "MULTI_TURN_ACTION_INITIAL_USER_PROMPT": (
          "e607b6d6dc37b71169b4d9a4149ef0f9dfe5c0d88d05f5698d86a8b23cc8ef80"
      ),
      "MULTI_TURN_ACTION_FOLLOWUP_USER_PROMPT": (
          "a49f9f0b85c7d20f96a0d0fbdb2b657164d10464d4d4bb7aa626b828e5585b4a"
      ),
      "USER_SIMULATOR_ACTION_RESPONSE_PROMPT": (
          "5d0db0074ff5c7074135301300db6d35eaea954daf31e7eea2b6f954949a8ae6"
      ),
      "USER_GOALS_USER_SIMULATOR_SYSTEM_PROMPT": (
          "21070a17267efddf0b626c99ee39d895597ec381dc885bafb2cbc13654f9e1d6"
      ),
  }

  assert {
      name: _sha256(getattr(prompts, name)) for name in expected
  } == expected
