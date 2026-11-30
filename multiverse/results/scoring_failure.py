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

"""Trusted marker for "inference complete, scoring did not conclude".

The worker emits this first-line marker when inference completes but scoring
fails, such as an unparseable verdict, context limit, or exhausted retries.
Publication admits the untouched inference artifact as
``published_inference_only`` and a rerun re-scores it (``classify_result_state``
reports such an artifact
as ``inputs_only``). A sample still never counts as scored without a valid
scoring stamp.
"""

from __future__ import annotations

import dataclasses
import json
import re
from typing import Any
from typing import Dict
from typing import Mapping
from typing import Optional

SCORING_FAILURE_MARKER = "OUTPUT_SCORING_FAILURE_JSON:"
PUBLISHED_INFERENCE_ONLY_STATUS = "published_inference_only"
SCORING_FAILED_REASON = "scoring_failed"

_TOKEN_RE = re.compile(r"^[a-z0-9_.-]{1,80}$")
_FIELDS = {"scoring_status", "error_kind"}


@dataclasses.dataclass(frozen=True)
class ScoringFailure:
  """Bounded, host-owned description of why scoring did not conclude."""

  error_kind: str
  scoring_status: str = "failed"

  def __post_init__(self) -> None:
    if self.scoring_status != "failed":
      raise ValueError(f"Unsupported scoring status: {self.scoring_status!r}")
    if not isinstance(self.error_kind, str) or not _TOKEN_RE.fullmatch(
        self.error_kind
    ):
      raise ValueError(f"Invalid scoring failure kind: {self.error_kind!r}")

  @classmethod
  def from_mapping(cls, candidate: object) -> Optional["ScoringFailure"]:
    if not isinstance(candidate, Mapping) or set(candidate) != _FIELDS:
      return None
    try:
      return cls(
          error_kind=candidate.get("error_kind"),
          scoring_status=candidate.get("scoring_status"),
      )
    except (TypeError, ValueError):
      return None

  def to_record(self) -> Dict[str, Any]:
    return {
        "scoring_status": self.scoring_status,
        "error_kind": self.error_kind,
    }


def safe_scoring_failure_kind(
    value: object, default: str = "scorer_failed"
) -> str:
  text = re.sub(r"[^a-z0-9_.-]+", "_", str(value or "").strip().lower())
  text = text.strip("_")[:80]
  return text or default


def format_scoring_failure_marker(
    failure: ScoringFailure, diagnostic: str = ""
) -> str:
  marker = (
      SCORING_FAILURE_MARKER
      + " "
      + json.dumps(failure.to_record(), sort_keys=True)
  )
  diagnostic = (diagnostic or "").strip()
  return marker if not diagnostic else marker + "\n" + diagnostic


def parse_scoring_failure_marker(value: object) -> Optional[ScoringFailure]:
  """Parse only the first non-empty line; prose carries no authority."""
  first_line = next(
      (line for line in str(value or "").splitlines() if line.strip()), ""
  )
  if not first_line.startswith(SCORING_FAILURE_MARKER):
    return None
  try:
    candidate = json.loads(first_line.partition(":")[2].strip())
  except (json.JSONDecodeError, TypeError):
    return None
  return ScoringFailure.from_mapping(candidate)
