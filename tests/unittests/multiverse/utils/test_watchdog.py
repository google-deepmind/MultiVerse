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

"""Tests for the liveness watchdog.

The signal-delivery path is Linux-only (signal.pthread_kill + SIGUSR1) so we
can't unit-test the actual interruption on macOS CI. Instead we test:
  - the polling loop's hung/active classification
  - heartbeat plumbing through TimingCollector context managers
  - the env-flag gating (start() returns False when disabled)

The on-Linux interruption is covered by the integration smoke test.
"""

import os
import sys
import threading
import time
import unittest
from unittest import mock

from multiverse.utils import watchdog


class TestWatchdogGating(unittest.TestCase):
  """Watchdog must be off by default and respect the env flag."""

  def setUp(self):
    watchdog.stop()

  def tearDown(self):
    watchdog.stop()

  def test_disabled_by_default(self):
    os.environ.pop(watchdog._ENV_FLAG, None)
    self.assertFalse(watchdog.start(threshold_seconds=1))
    self.assertFalse(watchdog.is_running())

  def test_enabled_via_env_flag_on_linux(self):
    os.environ[watchdog._ENV_FLAG] = "true"
    try:
      started = watchdog.start(threshold_seconds=1)
      if sys.platform.startswith("linux"):
        self.assertTrue(started)
      else:
        # Non-Linux: even with the flag, watchdog refuses to start.
        self.assertFalse(started)
    finally:
      os.environ.pop(watchdog._ENV_FLAG, None)
      watchdog.stop()

  def test_force_bypasses_env_flag(self):
    os.environ.pop(watchdog._ENV_FLAG, None)
    # `force=True` is for tests; still constrained by platform support.
    if sys.platform.startswith("linux"):
      self.assertTrue(watchdog.start(threshold_seconds=1, force=True))
    else:
      self.assertFalse(watchdog.start(threshold_seconds=1, force=True))


class TestWatchdogPollingLogic(unittest.TestCase):
  """The poll loop's job is to detect inactivity > threshold and call _fire().

  We don't actually want to deliver SIGUSR1 in tests (it would kill the
  test runner). Instead we patch _fire() to record that it would have fired,
  and verify the polling loop correctly classifies hung vs. active.
  """

  def setUp(self):
    watchdog.stop()
    self.fired = threading.Event()

    def fake_fire():
      self.fired.set()

    # Patch the singleton's _fire method so polling never sends a real
    # signal. This isolates the "did the loop decide to fire?" decision
    # from the platform-dependent signal delivery.
    self._fire_patcher = mock.patch.object(
        watchdog._watchdog, "_fire", side_effect=fake_fire
    )
    self._fire_patcher.start()

  def tearDown(self):
    self._fire_patcher.stop()
    watchdog.stop()

  def _start(self, threshold_seconds: float):
    # Force-start regardless of platform / env flag so we can exercise
    # the polling loop's logic on any OS.
    if not sys.platform.startswith("linux") and not hasattr(
        __import__("signal"), "pthread_kill"
    ):
      self.skipTest("watchdog requires pthread_kill (Linux/macOS only)")
    # The watchdog's _is_supported_platform() also requires linux, so
    # we additionally patch it to return True for the test.
    with mock.patch.object(
        watchdog, "_is_supported_platform", return_value=True
    ):
      self.assertTrue(watchdog.start(threshold_seconds, force=True))

  def test_fires_when_no_heartbeat_for_longer_than_threshold(self):
    self._start(threshold_seconds=0.5)
    # Don't heartbeat. Poll runs every 1s; deadline is 0.5s; so it fires
    # on the first poll after start (~1.0-1.5s).
    self.assertTrue(self.fired.wait(timeout=3.0), "watchdog should have fired")

  def test_does_not_fire_when_heartbeats_keep_arriving(self):
    """The critical property: a long-running but progressing run is NOT killed.

    We heartbeat every 0.2s for 2.5s with a 0.5s threshold. The poll loop
    runs every 1s and should never observe a gap > 0.5s.
    """
    self._start(threshold_seconds=0.5)

    # Iteration-bounded (~2.6s of real sleeps) rather than clock-bounded:
    # a `while time.monotonic() < end_at` loop never terminates when an
    # earlier test leaks a patched/frozen clock (time.sleep stays real but
    # monotonic stops advancing), which hung full-suite runs.
    for _ in range(13):
      watchdog.heartbeat()
      time.sleep(0.2)

    self.assertFalse(
        self.fired.is_set(),
        "watchdog fired on an active run that was heartbeating regularly",
    )

  def test_stop_after_fire_does_not_crash(self):
    self._start(threshold_seconds=0.5)
    self.assertTrue(self.fired.wait(timeout=3.0))
    # Stop is called by the orchestration cleanup; must be safe even
    # when the poller already detected the timeout.
    watchdog.stop()


class TestTimingCollectorHeartbeats(unittest.TestCase):
  """time_phase / time_call must heartbeat on entry and exit so any LLM or
  tool call automatically signals progress."""

  def setUp(self):
    watchdog.stop()
    self.heartbeat_calls = 0

    def count(*_args, **_kwargs):
      self.heartbeat_calls += 1

    # Patch the module-level heartbeat() so we observe each invocation
    # without standing up the full poller thread.
    from multiverse.utils import timing as timing_mod

    self._patcher = mock.patch.object(
        timing_mod._watchdog, "heartbeat", side_effect=count
    )
    self._patcher.start()

  def tearDown(self):
    self._patcher.stop()

  def test_time_phase_heartbeats_on_entry_and_exit(self):
    from multiverse.utils.timing import timing

    with timing.time_phase("setup"):
      pass

    # One on entry, one on exit.
    self.assertEqual(self.heartbeat_calls, 2)

  def test_time_call_heartbeats_on_entry_and_exit(self):
    from multiverse.utils.timing import timing

    with timing.time_call("llm:fake-model"):
      pass

    self.assertEqual(self.heartbeat_calls, 2)

  def test_nested_phases_heartbeat_at_each_boundary(self):
    from multiverse.utils.timing import timing

    with timing.time_phase("outer"):
      with timing.time_call("llm:foo"):
        pass

    # Two boundaries × 2 contexts = 4 heartbeat calls.
    self.assertEqual(self.heartbeat_calls, 4)


if __name__ == "__main__":
  unittest.main()
