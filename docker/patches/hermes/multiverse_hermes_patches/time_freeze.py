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

"""Pin `hermes_time.now()` to the sample's frozen simulation time.

Hermes injects a wall-clock timestamp into every system prompt
(`agent/system_prompt.py`: ``Conversation started: {now.strftime(...)}``)
via ``hermes_time.now()``, which is real ``datetime.now()`` with only a
timezone override — no fake-time hook. The simulated multiverse, however,
is frozen at the sample's date (freezegun in the harness API server, and
the orchestrator prompt's ``CURRENT DATETIME`` context block). Without
this patch the model sees two conflicting dates in one prompt and date
arithmetic ("this Friday", "tomorrow") becomes a coin flip on which
anchor it picks — a Hermes-only handicap, since the bare harness agent only ever
sees the frozen date.

The runner extracts the sample's frozen datetime and passes it into the
hermes container as ``HERMES_FAKE_NOW`` (ISO-8601). When set, every
``hermes_time.now()`` caller gets the frozen time. When unset (normal
interactive use of the image), behavior is unchanged.

Blast radius (verified at git@023149f6): the only ``hermes_time.now()``
callers are ``agent/system_prompt.py`` (the intended target) and ``cron/``
(scheduler/jobs — unused on our oneshot/ACP eval paths). The skills
subsystem stamps ``.usage.json`` (created_at / last_used_at / archive
names) with ``datetime.now(timezone.utc)`` DIRECTLY, not via hermes_time,
so the freeze does NOT perturb skill timestamps or curator recency — they
stay on real wall-clock time.

This patches the ``hermes_time.now`` module attribute at .pth time, before
any hermes module is imported. ``agent.system_prompt`` is imported later
(during a run) and binds ``now`` through hermes_time at that point, so it
gets the patched function whether its import is lazy or eager. The patch's
real dependency is therefore that system_prompt keeps routing its timestamp
through hermes_time at all — guarded at image-build time by an anchor
assertion in docker/hermes.Dockerfile that fails the build loudly if upstream
switches to a direct datetime.now().

Idempotent. Installed at Python startup via the ``multiverse_hermes_patches.pth``
file dropped into site-packages (same mechanism as the parallel-call
fix and retry_unify). Reverse-engineered from hermes_time.py at
git@023149f6.
"""

from __future__ import annotations

from datetime import datetime
import os
import sys


def _install() -> None:
  raw = os.environ.get("HERMES_FAKE_NOW", "").strip()
  if not raw:
    return  # no freeze requested — leave hermes_time untouched

  try:
    frozen = datetime.fromisoformat(raw)
  except ValueError:
    sys.stderr.write(
        f"[hermes-patch] time_freeze: unparseable HERMES_FAKE_NOW={raw!r};"
        " leaving real clock\n"
    )
    return

  try:
    import hermes_time
  except ImportError:
    sys.stderr.write(
        "[hermes-patch] time_freeze: hermes_time not importable; skipped\n"
    )
    return

  if getattr(hermes_time, "_multiverse_time_freeze_installed", False):
    return

  if frozen.tzinfo is None:
    # hermes_time.now() always returns tz-aware; match that contract.
    frozen = frozen.astimezone()

  def _frozen_now() -> datetime:
    return frozen

  hermes_time.now = _frozen_now
  hermes_time._multiverse_time_freeze_installed = True
  sys.stderr.write(
      f"[hermes-patch] hermes_time.now pinned to {frozen.isoformat()}"
      " (HERMES_FAKE_NOW)\n"
  )


_install()
