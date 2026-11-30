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

"""Force `agent.retry_utils.jittered_backoff` to ignore caller-supplied
base_delay / max_delay / jitter_ratio and always use the unified policy:

    base_delay = 1.0
    max_delay = 30.0
    jitter_ratio = 1.0

This keeps retry behaviour consistent across harnesses using the shared
`RETRY_POLICY_INITIAL`, `RETRY_POLICY_CAP`, and `RETRY_POLICY_JITTER` values.
Without it, Hermes' two callers in
`agent.conversation_loop` pass their own ad-hoc values
(`base_delay=5.0, max_delay=120.0` at line 1516; `base_delay=2.0, max_delay=60.0`
at line 3394).

Implementation: wrap the original `jittered_backoff` so any kwargs are
discarded and the policy values are used unconditionally. Then patch BOTH
`agent.retry_utils.jittered_backoff` AND `agent.conversation_loop.
jittered_backoff` — the conversation_loop module has already done
`from agent.retry_utils import jittered_backoff` at import time, so just
patching the source module isn't enough to redirect the existing
attribute.

Idempotent. Installed at Python startup via the `multiverse_hermes_patches.pth`
file dropped into site-packages (same mechanism as the parallel-call
fix). Reverse-engineered from agent/retry_utils.py + conversation_loop.py
at git@023149f6.
"""

from __future__ import annotations

import sys
from typing import Any

# Unified retry policy — single source of truth in
# multiverse/utils/retry_policy.py. docker/hermes.Dockerfile
# COPYs that one file into the image's site-packages as a top-level
# `retry_policy` module so this import resolves inside the hermes
# container without dragging in the rest of the orchestrator package.
from retry_policy import RETRY_POLICY_CAP as _MAX_DELAY
from retry_policy import RETRY_POLICY_INITIAL as _BASE_DELAY
from retry_policy import RETRY_POLICY_JITTER as _JITTER_RATIO


def _make_unified_backoff(original):
  """Return a `jittered_backoff` replacement that ignores caller-supplied
  base_delay / max_delay / jitter_ratio and routes through the original
  implementation with the unified policy values."""

  def _patched(attempt: int, **_ignored: Any) -> float:
    wait_seconds = original(
        attempt,
        base_delay=_BASE_DELAY,
        max_delay=_MAX_DELAY,
        jitter_ratio=_JITTER_RATIO,
    )
    # This is deliberately a bounded, content-free diagnostic. The provider
    # proxy records the HTTP phases for each attempt; this line makes the SDK-
    # owned gap between attempts visible without logging prompts, responses,
    # credentials, or exception prose.
    print(
        "[hermes-provider-phase] phase=retry_backoff"
        f" attempt={attempt} wait_seconds={float(wait_seconds):.3f}",
        file=sys.stderr,
        flush=True,
    )
    return wait_seconds

  _patched.__wrapped__ = original  # for inspection / future re-patching
  return _patched


def install() -> None:
  """Replace `jittered_backoff` everywhere it has been bound. Idempotent."""
  try:
    import agent.retry_utils as _ru
  except ImportError:
    return
  if getattr(_ru, "_multiverse_retry_unify_installed", False):
    return

  original = _ru.jittered_backoff
  patched = _make_unified_backoff(original)

  # 1. Source-of-truth module.
  _ru.jittered_backoff = patched

  # 2. Any module that has already done `from agent.retry_utils import
  #    jittered_backoff` holds its own binding. Patch the known caller.
  try:
    import agent.conversation_loop as _cl

    if hasattr(_cl, "jittered_backoff"):
      _cl.jittered_backoff = patched
  except ImportError:
    pass

  _ru._multiverse_retry_unify_installed = True
  print(
      "[hermes-patch] agent.retry_utils.jittered_backoff replaced"
      f" (unified policy: base={_BASE_DELAY}s, max={_MAX_DELAY}s,"
      f" jitter={_JITTER_RATIO})",
      file=sys.stderr,
      flush=True,
  )


install()
