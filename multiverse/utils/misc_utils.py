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

"""Helpers for parsing model, verifier and simulated-user responses."""

import re

# --- Verifier verdict-line extraction ---
# Two output conventions live in the verifier prompts:
#   1. "Evaluation: <TAG>"          — used by database and instruction verifiers
#   2. "responses_are_same: <BOOL>" — used by the final response verifier
# Each pattern is case-insensitive and tolerates **bold**/quotes/whitespace
# variants. The extractor takes the LAST match in the response so template
# echoes earlier in the prompt don't shadow the model's final verdict.
# `(?<![A-Za-z0-9_-])` anchors the label so strings such as
# `Self-Evaluation: false` or `not_responses_are_same: true` are not mistaken
# for the verdict.
_LABEL_START = r"(?<![A-Za-z0-9_-])"
_EVALUATION_LINE_PATTERN = re.compile(
    r"(?:^|[\r\n]+)\s*(?:\*+)?"
    + _LABEL_START
    + r'Evaluation(?:\*+)?[:\s"\']*\s*(?:\r?\n\s*)?([^\r\n]+)',
    re.IGNORECASE,
)
# Accept inline verdicts as well as line-start verdicts. The label anchor
# prevents matching the tail of another word, such as `Self-Evaluation`.
_EVALUATION_LINE_PATTERN_FALLBACK = re.compile(
    r"(?:\*+)?"
    + _LABEL_START
    + r'Evaluation(?:\*+)?[:\s"\']*\s*(?:\r?\n\s*)?([^\r\n]+)',
    re.IGNORECASE,
)
# Capture ONLY the labeled boolean token, never the rest of the line. The
# pattern must not substring-test an entire annotated verdict such as
#   responses_are_same: false, ... the true claim differs
# Anything that is not exactly true/false fails to match and leaves the
# verdict unresolved (None) instead of guessing.
_RESPONSES_ARE_SAME_PATTERN = re.compile(
    r"(?:\*+)?" + _LABEL_START + r"responses_are_same(?:\*+)?"
    r'\s*[:=]?\s*["\']?(true|false)\b',
    re.IGNORECASE,
)


def extract_evaluation(
    text: str,
    pattern=_EVALUATION_LINE_PATTERN,
    fallback_pattern=_EVALUATION_LINE_PATTERN_FALLBACK,
) -> str:
  """Pull the verifier verdict token (e.g. 'CORRECT_CHANGES') out of LLM text.

  Returns the cleaned token uppercased, or "" if no match.
  """
  matches = pattern.findall(text)
  if not matches and fallback_pattern:
    matches = fallback_pattern.findall(text)
  if not matches:
    return ""
  val = matches[-1].strip()
  val = re.sub(r'^[\[\(\{"\'\s]+', "", val)
  val = re.sub(r'[\]\)\}"\'\s,]+$', "", val)
  val = (
      val.replace('"', "")
      .replace("'", "")
      .replace(",", "")
      .replace("*", "")
      .replace("`", "")
      .strip()
  )
  return val.upper()


def get_text_from_response(response):
  # Extract content from response, skipping thinking blocks
  if hasattr(response, "content"):
    if isinstance(response.content, list):
      text_content = ""
      for part in response.content:
        if isinstance(part, dict) and part.get("type") == "thinking":
          pass  # Skip thinking blocks, extract only text
        elif isinstance(part, dict) and part.get("type") == "text":
          text_content += part.get("text", "")
        elif isinstance(part, str):
          text_content += part
      return text_content.strip()
    else:
      if response.content is None:
        return ""
      return str(response.content).strip()

  return ""


def parse_response_in_user_response(response_str):
  RESPONSE_REGEX = r"<response>(.*?)(?:<\/response>|$)"
  user_response_match = re.search(RESPONSE_REGEX, response_str, re.DOTALL)
  if user_response_match:
    user_response_str = user_response_match.group(1)
    return user_response_str.strip()
  return None


def parse_user_response(response_str):
  """Classifies a simulated-user reply as RESPONSE, COMPLETED or ERROR."""
  # Check for the bare completion marker.
  if response_str.strip() == "</completed>":
    return "COMPLETED", "</completed>"

  if "<response>" in response_str:
    parsed_response_str = parse_response_in_user_response(response_str)
    if parsed_response_str is None:
      return "ERROR", response_str

    # Strip </completed> from parsed content if model incorrectly included it
    # (model may output <response>content</completed> instead of <response>content</response>)
    clean_content = parsed_response_str.replace("</completed>", "").strip()

    # If there's meaningful content, treat as a RESPONSE regardless of </completed>
    # The system instruction says </completed> should be the ONLY response when ending,
    # so if there's other content, the model made a mistake but we should use the content
    if clean_content:
      return "RESPONSE", clean_content

    # Only treat as COMPLETED if the response is empty/only contains </completed>
    if "</completed>" in response_str:
      return "COMPLETED", "</completed>"

    # Empty tagged output is no more authoritative than empty plain text.
    # Only the explicit completion marker may end the simulator turn.
    return "ERROR", response_str

  # The simulator's system prompt asks for plain text without <response> tags.
  stripped = response_str.strip()
  # An empty generation is not the simulator's explicit completion marker.
  # Classify it as malformed so BareHarnessAgent uses its existing bounded retry
  # path instead of silently ending the multi-turn task.
  if not stripped:
    return "ERROR", response_str
  if "</completed>" in stripped:
    # Strip any text around </completed> — if it's the dominant content, treat as completed
    without_tag = stripped.replace("</completed>", "").strip()
    if not without_tag:
      return "COMPLETED", "</completed>"
    return "RESPONSE", without_tag
  return "RESPONSE", stripped


UNSUPPORTED_ATTACHMENT_MARKER = "current_uploaded_file"

_ATTACHMENT_MARKER_RE = re.compile(
    r"<\s*" + UNSUPPORTED_ATTACHMENT_MARKER + r"\b[^>]*>", re.IGNORECASE
)


def reject_unsupported_attachment(additional_data) -> None:
  """Raise if `additional_data` carries a non-text attachment.

  Detects the marker with a regex rather than by parsing. additional_data is
  free text that may contain XML-like tags, and ordinary content such as
  "Use x < y" is not valid XML. Only the exact unsupported marker matters
  here.

  Call this once, where additional_data enters the run, before the ST/MT
  split, so that single-turn and multi-turn tasks are checked alike.
  """
  if not additional_data or not isinstance(additional_data, str):
    return
  if _ATTACHMENT_MARKER_RE.search(additional_data):
    from multiverse.exceptions import UnsupportedSampleCapabilityError

    raise UnsupportedSampleCapabilityError("image/file attachment input")
