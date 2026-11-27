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

"""Shared normalization for harness responses with no model-authored text."""

from __future__ import annotations

# OpenHands needs a nonempty internal value to distinguish a completed step
# from a missing transport response.  It is harness metadata, not text authored
# by the model, and must never be shown to the simulated user.
OPENHANDS_NO_OUTPUT_SENTINEL = "OpenHands completed without any text output"


def is_empty_response_text(value: object) -> bool:
  """Return whether ``value`` contains no model-authored response text."""
  text = str(value or "").strip()
  return not text or text == OPENHANDS_NO_OUTPUT_SENTINEL


def response_text_for_user_simulator(value: object) -> str:
  """Remove harness-only empty markers before constructing an MT prompt."""
  if is_empty_response_text(value):
    return ""
  return str(value)


__all__ = [
    "OPENHANDS_NO_OUTPUT_SENTINEL",
    "is_empty_response_text",
    "response_text_for_user_simulator",
]
