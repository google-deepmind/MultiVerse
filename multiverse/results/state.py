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

"""Classification of persisted inference and scoring state."""

from __future__ import annotations

from typing import Optional

from multiverse.verification.score_outputs import DIMENSION_ERROR
from multiverse.verification.score_outputs import has_autorater_outputs
from multiverse.verification.scoring import autorater_dimension_status
from multiverse.verification.scoring import validate_scoring_stamp

_BUDGET_TERMINATION_REASONS = ("model_call_budget",)
_SCOREABLE_TERMINATION_REASONS = frozenset({
    "completed",
    "content_filter",
    "context_window",
    "model_call_budget",
    "json_decode",
    "malformed",
    "output_limit",
    "policy_block",
})


def classify_result_state(
    existing: dict,
    retry_budgeted: bool = False,
    *,
    require_valid_scoring_stamp: bool = False,
) -> Optional[str]:
  """Map one persisted payload to ``scored``, ``inputs_only``, or missing.

  Skips are retried, and so is a result whose termination reason is outside
  the scoreable set. A result with no trustworthy execution boundary is not a
  scoreable inference record even if it contains stale scoring fields.
  Ordinary model failures can legitimately contain no ``ai`` log entry, so a
  declared scoreable termination reason plus a completed assertion boundary
  is also accepted as execution evidence.
  """
  if existing.get("skipped"):
    return None
  if (
      retry_budgeted
      and existing.get("termination_reason") in _BUDGET_TERMINATION_REASONS
  ):
    return None
  if (
      "termination_reason" in existing
      and existing.get("termination_reason")
      not in _SCOREABLE_TERMINATION_REASONS
  ):
    # A terminal reason outside the scoreable set, including an
    # execution-owned one, is not silently promoted into a model verdict. It
    # must be deliberately added to the scoreable set once its semantics are
    # known. A record without a termination reason is classified through its
    # model activity.
    return None
  logs = existing.get("model_logs")
  has_activity = isinstance(logs, list) and any(
      isinstance(entry, dict) and entry.get("type") == "ai" for entry in logs
  )
  # Inference records declare ``final_assertion_outcome`` (they start it at
  # ``None`` and replace it with a bool only after the verifier completes).
  # An explicit non-bool therefore proves that the inference is incomplete
  # and must not be resumed/scored. Absence of the field alone does not
  # invalidate an otherwise fully autorated result.
  assertion_declared = "final_assertion_outcome" in existing
  has_terminal_assertion = isinstance(
      existing.get("final_assertion_outcome"), bool
  )
  if assertion_declared and not has_terminal_assertion:
    return None
  scoreable_terminal = (
      existing.get("termination_reason") in _SCOREABLE_TERMINATION_REASONS
  )
  has_execution_evidence = has_activity or (
      scoreable_terminal and has_terminal_assertion
  )
  if not has_execution_evidence:
    return None
  if has_autorater_outputs(existing):
    if require_valid_scoring_stamp:
      stamp_valid, _ = validate_scoring_stamp(existing)
      if stamp_valid:
        return "scored"
    else:
      # Without strict validation, a score that lacks a host-owned scoring
      # identity or the persisted vote envelope still reads as scored. The
      # scheduler and every publication boundary request strict stamp
      # validation, so such a score is rerated rather than reused.
      status = autorater_dimension_status(existing)
      if not any(state == DIMENSION_ERROR for state in status.values()):
        return "scored"
  return "inputs_only"
