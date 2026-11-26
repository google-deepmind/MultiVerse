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

"""Small output helpers used by the runner.

This module deliberately does not inspect, size-limit, or quarantine retained
artifacts. Benchmark output belongs to the benchmark operator. These helpers
only avoid leaking known credentials through trusted diagnostics.
"""

from __future__ import annotations

import base64
import re
from urllib.parse import quote_from_bytes

# OpenRouter's 403 key-limit response includes a dashboard URL containing both
# a workspace slug and a stable 64-hex key identifier. Neither is the bearer
# token, but persisting the URL discloses account/key identity. Keep this
# deliberately narrower than a generic URL scrubber: other URLs remain useful
# diagnostics and must stay unchanged.
_OPENROUTER_KEY_MANAGEMENT_URL = re.compile(
    r"https://openrouter\.ai/workspaces/[^/\s?#]+/keys/[0-9a-f]{64}"
    r"(?:[?#][^\s]*)?",
    re.IGNORECASE,
)


def redact_provider_management_identifiers(text: str) -> str:
  """Remove stable identifiers from known provider management URLs."""
  return _OPENROUTER_KEY_MANAGEMENT_URL.sub(
      "[REDACTED_OPENROUTER_MANAGEMENT_URL]",
      text,
  )


def _credential_patterns(
    values: tuple[str, ...],
) -> tuple[tuple[str, bytes], ...]:
  patterns: dict[bytes, str] = {}
  for value in values:
    raw = value.encode("utf-8")
    encodings = {
        "raw": raw,
        "base64": base64.b64encode(raw),
        "base64_unpadded": base64.b64encode(raw).rstrip(b"="),
        "base64url": base64.urlsafe_b64encode(raw),
        "base64url_unpadded": base64.urlsafe_b64encode(raw).rstrip(b"="),
        "hex": raw.hex().encode("ascii"),
        "percent": quote_from_bytes(raw, safe="").encode("ascii"),
        "percent_all": "".join(f"%{byte:02X}" for byte in raw).encode("ascii"),
    }
    for name, pattern in encodings.items():
      if pattern:
        patterns.setdefault(pattern, name)
  return tuple((name, pattern) for pattern, name in patterns.items())


def redact_credential_text(
    text: str, credential_values: tuple[str, ...]
) -> str:
  """Remove known credential material from trusted diagnostics.

  Besides the supplied secret values and their common ASCII encodings, this
  removes OpenRouter's workspace/key management URL, which carries stable
  account and key identity. The URL rule is provider- and shape-specific; it
  does not use error prose for classification and does not scrub arbitrary
  URLs.
  """
  redacted = redact_provider_management_identifiers(text)
  patterns = sorted(
      _credential_patterns(credential_values),
      key=lambda item: len(item[1]),
      reverse=True,
  )
  for _, pattern in patterns:
    try:
      rendered = pattern.decode("ascii")
    except UnicodeDecodeError:
      continue
    redacted = redacted.replace(rendered, "[REDACTED_CREDENTIAL]")
  return redacted
