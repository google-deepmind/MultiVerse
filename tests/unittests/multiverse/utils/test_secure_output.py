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

"""Tests for multiverse.utils.secure_output."""

from __future__ import annotations

import base64

from multiverse.utils.secure_output import redact_credential_text


def test_diagnostic_redaction_covers_raw_and_encoded_credentials():
  secret = "frozen-secret"
  encoded = base64.b64encode(secret.encode("utf-8")).decode("ascii")
  redacted = redact_credential_text(
      f"raw={secret} encoded={encoded}", (secret,)
  )
  assert secret not in redacted
  assert encoded not in redacted
  assert redacted.count("[REDACTED_CREDENTIAL]") == 2


def test_diagnostic_redaction_removes_openrouter_management_url():
  key_identifier = (
      "f2fca99102aa165289eccb25eb1d26359b7835ab18d8a9c4fb1091337e5a9240"
  )
  url = (
      "https://openrouter.ai/workspaces/google-generalized-agents/keys/"
      f"{key_identifier}?tab=limits#total"
  )

  redacted = redact_credential_text(
      f"Key limit exceeded. Manage it using {url}.",
      (),
  )

  assert key_identifier not in redacted
  assert "google-generalized-agents" not in redacted
  assert redacted == (
      "Key limit exceeded. Manage it using [REDACTED_OPENROUTER_MANAGEMENT_URL]"
  )


def test_diagnostic_redaction_does_not_scrub_unrelated_urls_or_short_ids():
  values = (
      (
          "https://example.com/workspaces/team/keys/"
          "f2fca99102aa165289eccb25eb1d26359b7835ab18d8a9c4fb1091337e5a9240"
      ),
      "https://openrouter.ai/models/anthropic/claude-sonnet-4",
      "https://openrouter.ai/workspaces/team/keys/not-a-64-hex-identifier",
  )

  for value in values:
    assert redact_credential_text(value, ()) == value
