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

"""Disable Hermes session auto-titles in MultiVerse evaluations.

Hermes starts a background provider request after the first completed exchange
to invent a human-friendly session title.  MultiVerse never reads or publishes
that title: each benchmark task already has a trusted sample ID, and the ACP
session is discarded after the task.  The background request therefore adds
cost and provider-specific failure modes after the model's real answer is
complete.  In particular, adaptive-thinking Claude rejects the title helper's
hard-coded ``temperature=0.3``.

Replace only ``agent.title_generator.maybe_auto_title`` with an idempotent
no-op.  The ACP server imports that symbol lazily at the call site, so applying
this at Python startup prevents the unused request without changing the main
agent call path, transcript, or score.
"""

from __future__ import annotations

import sys


def install() -> None:
  try:
    import agent.title_generator as title_generator
  except ImportError:
    return

  if getattr(title_generator, "_multiverse_auto_title_disabled", False):
    return

  def _disabled_maybe_auto_title(*args, **kwargs) -> None:
    return None

  title_generator.maybe_auto_title = _disabled_maybe_auto_title
  title_generator._multiverse_auto_title_disabled = True
  print(
      "[hermes-patch] unused session auto-title generation disabled",
      file=sys.stderr,
      flush=True,
  )


install()
