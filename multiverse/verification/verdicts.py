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

"""Parse verifier responses without invoking models or mutating results."""

import json
import re
from typing import Optional

from multiverse.utils.misc_utils import _RESPONSES_ARE_SAME_PATTERN


def _agreed_named_verdict(
    text: object,
    positive: str,
    negative: str,
    *,
    whole_line_aliases: Optional[dict[str, bool]] = None,
) -> Optional[bool]:
  """Return a verdict only when every exact label in the response agrees.

  Compatibility aliases, when supplied by one specific verifier, carry
  authority only as an uppercase, whole ``Evaluation: ...`` line. This does
  not turn ordinary prose containing words such as ``pass`` or ``fail`` into
  a score.
  """
  if not isinstance(text, str) or not text.strip():
    return None
  named_labels = re.findall(
      rf"(?<![A-Z0-9_])({re.escape(positive)}|{re.escape(negative)})(?![A-Z0-9_])",
      text.upper(),
  )
  verdicts = [label == positive for label in named_labels]
  if whole_line_aliases:
    alias_pattern = "|".join(re.escape(alias) for alias in whole_line_aliases)
    verdicts.extend(
        whole_line_aliases[alias]
        for alias in re.findall(
            rf"^[ \t]*Evaluation:[ \t]+({alias_pattern})[ \t]*\r?$",
            text,
            re.MULTILINE,
        )
    )
  if not verdicts or len(set(verdicts)) != 1:
    return None
  return verdicts[0]


def dblevel_verdict_from_output_text(dblevel_result) -> Optional[bool]:
  """CORRECT_CHANGES/INCORRECT_CHANGES from the dblevel rater text."""
  return _agreed_named_verdict(
      dblevel_result, "CORRECT_CHANGES", "INCORRECT_CHANGES"
  )


def instruction_verifier_verdict_from_output_text(
    instruction_result,
) -> Optional[bool]:
  """SATISFIES/FAILS_TO_SATISFY verdict from the instruction verifier."""
  return _agreed_named_verdict(
      instruction_result,
      "SATISFIES_ALL_EXPECTATIONS",
      "FAILS_TO_SATISFY_AT_LEAST_ONE_EXPECTATION",
      whole_line_aliases={
          "PASS": True,
          "FAIL": False,
          "FAILURE": False,
          "FAIL_TO_SATISFY_AT_LEAST_ONE_EXPECTATION": False,
      },
  )


def final_response_verifier_verdict_from_output_text(
    final_response_verifier_result,
) -> Optional[bool]:
  """responses_are_same from the final response verifier: JSON first (the documented
  format), regex fallback (raters often wrap or annotate the JSON)."""
  if (
      not isinstance(final_response_verifier_result, str)
      or not final_response_verifier_result.strip()
  ):
    return None

  # Collect every recognizable verdict and require agreement. Picking the
  # first or last silently converts a self-correction into an arbitrary score.
  verdicts = []

  clean = final_response_verifier_result.strip()
  fenced_whole_response = re.fullmatch(
      r"```[a-zA-Z]*\s*(.*?)\s*```", clean, re.DOTALL
  )
  if fenced_whole_response:
    clean = fenced_whole_response.group(1).strip()
  try:
    parsed = json.loads(clean)
    if isinstance(parsed, dict) and isinstance(
        parsed.get("responses_are_same"), bool
    ):
      # A whole-response JSON verdict is authoritative. Do not scan arbitrary
      # text in its explanation field as if it were another verdict.
      return parsed["responses_are_same"]
  except (json.JSONDecodeError, ValueError):
    pass

  structured_spans = []
  for start, end, parsed in _iter_embedded_json_objects(
      final_response_verifier_result
  ):
    structured_spans.append((start, end))
    if _final_response_candidate_is_echo(
        final_response_verifier_result, start, end
    ):
      continue
    if isinstance(parsed.get("responses_are_same"), bool):
      verdicts.append(parsed["responses_are_same"])

  for match in _RESPONSES_ARE_SAME_PATTERN.finditer(
      final_response_verifier_result
  ):
    if any(start <= match.start() < end for start, end in structured_spans):
      continue
    if _final_response_candidate_is_echo(
        final_response_verifier_result, match.start(), match.end()
    ):
      continue
    line_end = final_response_verifier_result.find("\n", match.end())
    if line_end < 0:
      line_end = len(final_response_verifier_result)
    if _FINAL_RESPONSE_BOOLEAN_ALTERNATIVE_RE.match(
        final_response_verifier_result[match.end() : line_end]
    ):
      continue
    token = match.group(1).strip().strip("\"'").lower()
    if token == "true":
      verdicts.append(True)
    elif token == "false":
      verdicts.append(False)

  if not verdicts or len(set(verdicts)) > 1:
    return None
  return verdicts[0]


_FINAL_RESPONSE_ECHO_INTRO_RE = re.compile(
    r"""^\s*(?:[-*#>]+\s*)?(?:example"""
    r"""(?:\s+(?:output\s+)?(?:format|response))?"""
    r"""|schema|template|placeholder|output\s+format|response\s+format)"""
    r"""\s*[:=-]?\s*$""",
    re.IGNORECASE,
)
_FINAL_RESPONSE_ECHO_SUFFIX_RE = re.compile(
    r"""^\s*[\(\[\{:;,.\-—]*\s*(?:"""
    r"""(?:(?:this|that|it|the\s+(?:above|value|verdict|result|json|output))"""
    r"""\s+)?(?:is|was)\s+(?:(?:only|just)\s+)?(?:(?:an?|the)\s+)?"""
    r"""(?:example(?:\s+format)?|schema|template|placeholder|"""
    r"""output\s+format|response\s+format)\b"""
    r"""|(?:this|that|it|the\s+(?:above|value|verdict|result|json|output))"""
    r"""\s+(?:shows?|illustrates?)\s+(?:(?:an?|the)\s+)?"""
    r"""(?:example(?:\s+format)?|schema|template|placeholder|"""
    r"""output\s+format|response\s+format)\b)""",
    re.IGNORECASE,
)
_FINAL_RESPONSE_BOOLEAN_ALTERNATIVE_RE = re.compile(
    r"""^\s*["']?\s*(?:/|\||\bor\b)\s*["']?\s*(?:true|false)\b""",
    re.IGNORECASE,
)
_FINAL_RESPONSE_WRAPPER_PREFIX_RE = re.compile(
    r"""^\s*(?:[-*#>]+\s*)?(?:(?:final\s+)?(?:json|output)|"""
    r"""(?:result|answer|json|output))(?:\s+(?:result|answer|json|output))?"""
    r"""\s*[:=-]?\s*$""",
    re.IGNORECASE,
)
_FINAL_RESPONSE_VERDICT_PREFIX_RE = re.compile(
    r"""^\s*(?:[-*#>]+\s*)?final\s+(?:result|answer)\s*[:=-]?\s*$""",
    re.IGNORECASE,
)


def _iter_embedded_json_objects(text: str):
  """Yield valid embedded JSON objects with their exact source spans."""
  decoder = json.JSONDecoder()
  cursor = 0
  while True:
    start = text.find("{", cursor)
    if start < 0:
      return
    try:
      parsed, end = decoder.raw_decode(text, start)
    except (json.JSONDecodeError, ValueError):
      cursor = start + 1
      continue
    cursor = max(end, start + 1)
    if isinstance(parsed, dict):
      yield start, end, parsed


def _final_response_candidate_is_echo(
    text: str, start: int, end: Optional[int] = None
) -> bool:
  """Whether a JSON/label candidate is introduced as an example or schema."""
  line_start = text.rfind("\n", 0, start) + 1
  same_line_prefix = text[line_start:start]
  if _FINAL_RESPONSE_ECHO_INTRO_RE.fullmatch(same_line_prefix):
    return True
  if end is not None:
    line_end = text.find("\n", end)
    if line_end < 0:
      line_end = len(text)
    if _FINAL_RESPONSE_ECHO_SUFFIX_RE.match(text[end:line_end]):
      return True
  if _FINAL_RESPONSE_VERDICT_PREFIX_RE.fullmatch(same_line_prefix):
    return False
  prefix_is_transparent = (
      not same_line_prefix.strip()
      or bool(re.fullmatch(r"""[\s\{\[,]*["']?""", same_line_prefix))
      or bool(_FINAL_RESPONSE_WRAPPER_PREFIX_RE.fullmatch(same_line_prefix))
  )
  if not prefix_is_transparent:
    return False

  earlier_lines = text[:line_start].splitlines()
  for line in reversed(earlier_lines[-3:]):
    stripped = line.strip()
    if not stripped or re.fullmatch(r"```[a-zA-Z]*", stripped):
      continue
    return bool(_FINAL_RESPONSE_ECHO_INTRO_RE.fullmatch(stripped))
  return False
