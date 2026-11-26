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

"""Tests for the centralized retry policy and source-patch parity.

Most agent paths read their retry parameters from ``model_utils``. OpenCode
1.14.48 has no matching configuration keys, so its pinned TypeScript source
patch mirrors the attempt and backoff-cap values and is checked here for drift.
"""

import json
from pathlib import Path
import re
import unittest
from unittest import mock

from multiverse.utils import model_utils


class TestRetryPolicyConstants(unittest.TestCase):
  """The single source of truth — constants must exist with documented values."""

  def test_attempts(self):
    self.assertEqual(model_utils.RETRY_POLICY_ATTEMPTS, 10)

  def test_initial_seconds(self):
    self.assertEqual(model_utils.RETRY_POLICY_INITIAL, 1.0)

  def test_cap_seconds(self):
    self.assertEqual(model_utils.RETRY_POLICY_CAP, 30.0)

  def test_base(self):
    self.assertEqual(model_utils.RETRY_POLICY_BASE, 2.0)

  def test_jitter(self):
    """Jitter factor must be exposed as a named constant (was implicit before)."""
    self.assertTrue(hasattr(model_utils, "RETRY_POLICY_JITTER"))
    self.assertEqual(model_utils.RETRY_POLICY_JITTER, 1.0)


class TestLlmRetryConfig(unittest.TestCase):
  """LLM Agent's tenacity retry decorator must derive from the policy."""

  def test_custom_stop_uses_attempts_constant(self):
    """Changing RETRY_POLICY_ATTEMPTS must affect custom_stop behaviour."""
    from tenacity import RetryCallState

    stop = model_utils.custom_stop()

    # build a fake retry state with a 429 exception
    class FakeExc(Exception):
      status_code = 429

    class FakeOutcome:

      def exception(self_inner):
        return FakeExc()

    state = type("S", (), {"outcome": FakeOutcome(), "attempt_number": 0})()
    # at attempt_number = ATTEMPTS, custom_stop must say stop
    state.attempt_number = model_utils.RETRY_POLICY_ATTEMPTS
    self.assertTrue(stop(state))
    # one less, still retrying
    state.attempt_number = model_utils.RETRY_POLICY_ATTEMPTS - 1
    self.assertFalse(stop(state))


class TestAdkRetryHelper(unittest.TestCase):
  """ADK's HttpRetryOptions must be derivable from the policy."""

  def test_helper_exists(self):
    """A helper returns the ADK retry options pre-populated from policy."""
    self.assertTrue(hasattr(model_utils, "make_adk_retry_config"))

  def test_helper_values_match_policy(self):
    opts = model_utils.make_adk_retry_config()
    self.assertEqual(opts.attempts, model_utils.RETRY_POLICY_ATTEMPTS)
    self.assertEqual(opts.initial_delay, model_utils.RETRY_POLICY_INITIAL)
    self.assertEqual(opts.max_delay, model_utils.RETRY_POLICY_CAP)
    self.assertEqual(opts.exp_base, model_utils.RETRY_POLICY_BASE)
    self.assertEqual(opts.jitter, model_utils.RETRY_POLICY_JITTER)


class TestOpenHandsRetryKwargs(unittest.TestCase):
  """OpenHands LLM ctor kwargs must be derivable from the policy."""

  def test_helper_exists(self):
    self.assertTrue(hasattr(model_utils, "make_openhands_retry_config"))

  def test_helper_values_match_policy(self):
    kw = model_utils.make_openhands_retry_config()
    self.assertEqual(kw["num_retries"], model_utils.RETRY_POLICY_ATTEMPTS)
    self.assertEqual(kw["retry_min_wait"], model_utils.RETRY_POLICY_INITIAL)
    self.assertEqual(kw["retry_max_wait"], model_utils.RETRY_POLICY_CAP)
    self.assertEqual(kw["retry_multiplier"], model_utils.RETRY_POLICY_BASE)


class TestOpenClawConfigCommands(unittest.TestCase):
  """OpenClaw native per-generation retry settings derive from the policy."""

  def test_helper_exists(self):
    self.assertTrue(hasattr(model_utils, "make_openclaw_retry_config"))

  def test_helper_returns_expected_commands(self):
    """Only the idle timeout is configured through gateway commands."""
    from multiverse.config import LLM_CALL_TIMEOUT_SECONDS

    cfg = model_utils.make_openclaw_retry_config()
    self.assertEqual(
        cfg["config set commands"],
        [
            "config set agents.defaults.llm.idleTimeoutSeconds"
            f" {LLM_CALL_TIMEOUT_SECONDS}"
        ],
    )

  def test_native_retry_settings_match_policy(self):
    cfg = model_utils.make_openclaw_retry_config()
    self.assertEqual(
        set(cfg["env vars"]), {"MULTIVERSE_OPENCLAW_RETRY_SETTINGS"}
    )
    settings = json.loads(cfg["env vars"]["MULTIVERSE_OPENCLAW_RETRY_SETTINGS"])
    self.assertEqual(
        settings,
        {
            "enabled": True,
            "maxRetries": model_utils.RETRY_POLICY_ATTEMPTS - 1,
            "baseDelayMs": int(model_utils.RETRY_POLICY_INITIAL * 1000),
            "maxBackoffMs": int(model_utils.RETRY_POLICY_CAP * 1000),
        },
    )
    for name in ("maxRetries", "baseDelayMs", "maxBackoffMs"):
      self.assertIs(type(settings[name]), int)
    # maxDelayMs controls provider retry-delay rejection, not backoff sleep.
    self.assertNotIn("maxDelayMs", settings)

  def test_native_retry_settings_read_dynamic_policy_bounds(self):
    for attempts, initial, cap in ((1, 0.25, 0.5), (4, 1.25, 2.5)):
      with self.subTest(attempts=attempts, initial=initial, cap=cap):
        with mock.patch.multiple(
            model_utils,
            RETRY_POLICY_ATTEMPTS=attempts,
            RETRY_POLICY_INITIAL=initial,
            RETRY_POLICY_CAP=cap,
        ):
          cfg = model_utils.make_openclaw_retry_config()
        settings = json.loads(
            cfg["env vars"]["MULTIVERSE_OPENCLAW_RETRY_SETTINGS"]
        )
        self.assertEqual(settings["maxRetries"], attempts - 1)
        self.assertEqual(settings["baseDelayMs"], int(initial * 1000))
        self.assertEqual(settings["maxBackoffMs"], int(cap * 1000))


class TestHermesRetryConfig(unittest.TestCase):
  """Hermes config.yaml retry settings must derive from the policy.

  Hermes exposes `providers.<id>.request_timeout_seconds` (per-request wall-
  clock) for the per-call budget, and `agent.api_max_retries` for the
  app-level retry count. The backoff shape itself is owned by Hermes
  (exp base 2s, cap 60s, honours 429 Retry-After), so the attempt COUNT is
  the only knob we drive from the unified policy — like the other harnesses.
  """

  def test_helper_exists(self):
    self.assertTrue(hasattr(model_utils, "make_hermes_retry_config"))
    self.assertTrue(hasattr(model_utils, "make_hermes_agent_config"))

  def test_helper_returns_provider_block(self):
    from multiverse.config import LLM_CALL_TIMEOUT_SECONDS

    cfg = model_utils.make_hermes_retry_config()
    # Must include google + anthropic + openai as a minimum so the
    # block applies regardless of which provider the run picks.
    self.assertIn("google", cfg)
    self.assertEqual(
        cfg["google"]["request_timeout_seconds"], LLM_CALL_TIMEOUT_SECONDS
    )

  def test_agent_config_attempts_match_policy(self):
    """agent.api_max_retries must track RETRY_POLICY_ATTEMPTS."""
    cfg = model_utils.make_hermes_agent_config()
    self.assertEqual(cfg["api_max_retries"], model_utils.RETRY_POLICY_ATTEMPTS)

  def test_tool_use_enforcement_disabled(self):
    """Must be False so Hermes skips the GOOGLE_MODEL_OPERATIONAL_GUIDANCE
    block (the filesystem-oriented directives that make Gemini refuse on
    most samples — see make_hermes_agent_config docstring)."""
    cfg = model_utils.make_hermes_agent_config()
    self.assertEqual(cfg["tool_use_enforcement"], False)

  def test_platform_blanked(self):
    """Must be the empty string so PLATFORM_HINTS lookup misses entirely
    (no 'You are a CLI AI Agent' framing). Empty falls through both
    branches in agent/system_prompt.py."""
    cfg = model_utils.make_hermes_agent_config()
    self.assertEqual(cfg["platform"], "")


class TestOpenCodeConfig(unittest.TestCase):
  """OpenCode config supplies timeouts; its source patch mirrors retry bounds."""

  def test_helper_exists(self):
    self.assertTrue(hasattr(model_utils, "make_opencode_retry_config"))

  def test_helper_returns_expected_timeouts(self):
    """Per-call timeout is config.LLM_CALL_TIMEOUT_SECONDS — same window
    as OpenClaw's idleTimeoutSeconds and OpenHands' OHLLM(timeout=...).
    It is intentionally NOT tied to RETRY_POLICY_CAP (which is a between-
    attempt wait cap, not a per-attempt budget).

    `timeout` and `chunkTimeout` are the only retry/timeout keys OpenCode
    honors under `provider.<id>.options`. We intentionally do NOT emit
    `maxRetries`: it is not a real OpenCode option (silently dropped), and
    OpenCode's actual retry is a hardcoded session-level loop. The patched
    repository-owned runtime enforces its attempt/backoff bounds at that real
    source boundary; the config helper must not invent a discarded key.
    """
    from multiverse.config import LLM_CALL_TIMEOUT_SECONDS

    expected_ms = int(LLM_CALL_TIMEOUT_SECONDS * 1000)
    opts = model_utils.make_opencode_retry_config()
    self.assertEqual(opts["google"]["options"]["timeout"], expected_ms)
    self.assertEqual(opts["google"]["options"]["chunkTimeout"], expected_ms)

  def test_source_patch_attempt_and_cap_literals_match_policy(self):
    """OpenCode's source-owned retry bounds must not drift from Python."""
    root = Path(__file__).resolve().parents[4]
    patch = (
        root / "docker/patches/opencode/opencode-bounded-retry-terminal.patch"
    ).read_text()

    attempts = re.search(
        r"^\+export const RETRY_MAX_ATTEMPTS = (\d+)$", patch, re.MULTILINE
    )
    cap = re.search(
        r"^ export const RETRY_MAX_DELAY_NO_HEADERS = ([\d_]+)",
        patch,
        re.MULTILINE,
    )
    self.assertIsNotNone(attempts)
    self.assertIsNotNone(cap)
    self.assertEqual(int(attempts.group(1)), model_utils.RETRY_POLICY_ATTEMPTS)
    self.assertEqual(
        int(cap.group(1).replace("_", "")),
        int(model_utils.RETRY_POLICY_CAP * 1000),
    )


class TestPolicyChangesPropagateEverywhere(unittest.TestCase):
  """Smoke: monkey-patch a policy constant and observe propagation."""

  def test_change_cap_propagates_to_all_helpers(self):
    """RETRY_POLICY_CAP changes propagate to helpers that derive a between-
    attempt wait cap from it (adk, openhands, llm, openclaw). OpenCode's
    per-call timeouts remain independent of its source-level retry bounds.
    """
    original = model_utils.RETRY_POLICY_CAP
    try:
      model_utils.RETRY_POLICY_CAP = 99.0
      self.assertEqual(model_utils.make_adk_retry_config().max_delay, 99.0)
      self.assertEqual(
          model_utils.make_openhands_retry_config()["retry_max_wait"], 99.0
      )
      cfg = model_utils.make_openclaw_retry_config()
      self.assertEqual(
          json.loads(cfg["env vars"]["MULTIVERSE_OPENCLAW_RETRY_SETTINGS"])[
              "maxBackoffMs"
          ],
          99000,
      )
      from multiverse.config import LLM_CALL_TIMEOUT_SECONDS

      self.assertEqual(
          model_utils.make_opencode_retry_config()["google"]["options"][
              "timeout"
          ],
          # Unchanged: tied to LLM_CALL_TIMEOUT_SECONDS, not RETRY_POLICY_CAP.
          int(LLM_CALL_TIMEOUT_SECONDS * 1000),
      )

      # LLM custom_wait uses CAP — verify by querying wait at high attempt
      class FakeExc(Exception):
        status_code = 429

      class FakeOutcome:

        def exception(self_inner):
          return FakeExc()

      wait = model_utils.custom_wait()
      state = type("S", (), {"outcome": FakeOutcome(), "attempt_number": 50})()
      # base_wait = min(initial * base^49, CAP) = CAP (since 2^49 >> 99)
      # wait = base_wait + uniform(0, base_wait) → in [CAP, 2*CAP]
      total = wait(state)
      self.assertGreaterEqual(total, 99.0)
      self.assertLessEqual(total, 198.0)
    finally:
      model_utils.RETRY_POLICY_CAP = original

  def test_non_retryable_wait_does_not_promise_a_retry(self):
    class FakeOutcome:

      @staticmethod
      def exception():
        return ValueError("permanent")

    state = type("S", (), {"outcome": FakeOutcome(), "attempt_number": 1})()
    wait = model_utils.custom_wait()

    with mock.patch("builtins.print") as print_mock:
      self.assertEqual(wait(state), 0.0)

    print_mock.assert_not_called()


if __name__ == "__main__":
  unittest.main()
