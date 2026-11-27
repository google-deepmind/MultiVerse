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

"""Real subprocess deadlines must hold under the evaluation's time freeze.

These tests run a real child process under a real freeze. A real-process test
without freezegun, or a freezegun test that only inspects mocked call
arguments, cannot detect a deadline computed on the frozen clock, which would
kill every healthy Gemini worker.
"""

import os
from pathlib import Path
import subprocess
import sys
import time
import types
import unittest

sys.path.insert(0, os.fspath(Path(__file__).resolve().parents[4]))

import freezegun

from multiverse.execution import worker  # installs patched_freeze_time globally

FREEZE_AT = "2026-01-15 12:00:00"


class SubprocessDeadlineUnderFreezeTest(unittest.TestCase):
  """Deadlines are real-clock even while the simulated date is frozen."""

  def test_ignore_list_keeps_subprocess_on_the_real_clock(self):
    with freezegun.freeze_time(FREEZE_AT):
      frozen = time.monotonic()
      real = subprocess._time()
    # Frozen reads are epoch-scale; a real monotonic is uptime-scale. If
    # subprocess ever rejoins the frozen domain, deadline math breaks in one
    # direction or the other.
    self.assertGreater(frozen, 1.0e9, "expected a frozen epoch-scale clock")
    self.assertLess(real, 1.0e9, "subprocess must use the REAL monotonic")

  def test_a_slow_but_healthy_child_completes(self):
    """A healthy child is not killed by the frozen clock."""
    with freezegun.freeze_time(FREEZE_AT):
      proc = subprocess.Popen(
          [sys.executable, "-c", "import time; time.sleep(2); print('done')"],
          stdin=subprocess.PIPE,
          stdout=subprocess.PIPE,
          stderr=subprocess.DEVNULL,
      )
      # Simulated wall-clock time must not expire the subprocess timeout.
      out, _ = proc.communicate(input=b"", timeout=60)
    self.assertEqual(proc.returncode, 0)
    self.assertIn(b"done", out)

  def test_a_hanging_child_times_out_near_the_real_deadline(self):
    """A genuinely hung child must be reaped, not waited on forever.

    Freezing subprocess instead of ignoring it would make the clock never
    advance, so this deadline would never expire and the call would block
    forever. Elapsed time is deliberately NOT asserted: no clock available
    inside a freeze measures real elapsed time reliably, so the assertions
    are on behaviour — it raises, and the child is reaped.
    """
    with freezegun.freeze_time(FREEZE_AT):
      proc = subprocess.Popen(
          [sys.executable, "-c", "import time; time.sleep(120)"],
          stdin=subprocess.PIPE,
          stdout=subprocess.PIPE,
          stderr=subprocess.DEVNULL,
      )
      with self.assertRaises(subprocess.TimeoutExpired):
        proc.communicate(input=b"", timeout=2)
      proc.kill()
      proc.wait(timeout=30)
    self.assertIsNotNone(proc.returncode, "child must be reaped")

  def test_google_prefixed_modules_stay_frozen_while_provider_sdk_stays_real(
      self,
  ):
    """The provider prefix must not match a module that only starts with it."""
    simulated = types.ModuleType("google_prefixed_connector.clock_probe")
    provider = types.ModuleType("google.auth.clock_probe")
    code = (
        "from datetime import datetime, timezone\n"
        "def now():\n"
        "  return datetime.now(timezone.utc)\n"
    )
    exec(code, simulated.__dict__)
    exec(code, provider.__dict__)
    sys.modules[simulated.__name__] = simulated
    sys.modules[provider.__name__] = provider
    try:
      with freezegun.freeze_time("2001-02-03 04:05:06"):
        self.assertEqual(
            simulated.now().isoformat(), "2001-02-03T04:05:06+00:00"
        )
        self.assertNotEqual(provider.now().year, 2001)
    finally:
      sys.modules.pop(simulated.__name__, None)
      sys.modules.pop(provider.__name__, None)


if __name__ == "__main__":
  unittest.main()
