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

"""Tests for the LLM error gate.

The gate is a thin wrapper around an LLM classifier. It must:
  1. Default to 'success' on any internal failure (LLM error, parse error,
     timeout, low confidence) — zero blast radius.
  2. Apply a structured verdict when the LLM returns a clean JSON with
     high confidence on a non-success category.
  3. Never raise from the gate function itself; the runner decides whether
     to convert a verdict into a RuntimeError.
  4. Carry an evidence_substring + reason field for debugability.
  5. Read its model + thresholds from a shared policy module so the
     production gate is configurable without code changes.
"""

import json
import unittest
from unittest.mock import MagicMock
from unittest.mock import patch


class TestErrorGateFailSafe(unittest.TestCase):
  """Gate must default to 'success' on any internal failure."""

  def test_returns_success_when_llm_raises(self):
    from multiverse.utils import error_gate

    def boom(*a, **kw):
      raise RuntimeError("LLM provider down")

    verdict = error_gate.classify(
        harness="opencode",
        response_text="agent did stuff",
        log_excerpt="...",
        elapsed_seconds=1.0,
        tool_calls_count=1,
        _call_llm=boom,
    )
    self.assertEqual(verdict["category"], "success")
    self.assertEqual(verdict["confidence"], 0.0)
    self.assertIn("gate error", verdict["reason"].lower())

  def test_returns_success_when_llm_returns_invalid_json(self):
    from multiverse.utils import error_gate

    verdict = error_gate.classify(
        harness="opencode",
        response_text="agent did stuff",
        log_excerpt="...",
        elapsed_seconds=1.0,
        tool_calls_count=1,
        _call_llm=lambda **kw: "not json {bad",
    )
    self.assertEqual(verdict["category"], "success")
    self.assertEqual(verdict["confidence"], 0.0)

  def test_returns_success_when_category_is_unknown(self):
    from multiverse.utils import error_gate

    verdict = error_gate.classify(
        harness="opencode",
        response_text="agent did stuff",
        log_excerpt="...",
        elapsed_seconds=1.0,
        tool_calls_count=1,
        _call_llm=lambda **kw: json.dumps({
            "category": "totally_made_up",
            "confidence": 0.99,
            "reason": "nope",
            "evidence_substring": "x",
        }),
    )
    self.assertEqual(verdict["category"], "success")

  def test_prose_like_phrases_never_match_response_bodies(self):
    """ "operation timed out" / "invalid json schema" are ordinary technical
    English an agent may write in a short real reply — they are recognized
    ONLY in error channels, never by the body scan."""
    from multiverse.utils import error_gate

    for body in (
        "The export operation timed out, so I retried and it succeeded.",
        "The config file has an invalid JSON schema; I fixed the field.",
    ):
      self.assertIsNone(
          error_gate.find_transient_infra_phrase(body),
          body,
      )

  def test_llm_malformed_verdict_on_nonempty_body_passes_through(self):
    """The LLM gate may kill a run as malformed only for EMPTY bodies: its
    plausibility judgment false-positived on a terse-but-real reply ("Not
    sent.") and terminated a live MT conversation. Non-empty content passes
    through with the opinion kept as advisory."""
    import json

    from multiverse.utils import error_gate

    llm = lambda **kw: json.dumps({  # noqa: E731
        "category": "malformed",
        "confidence": 0.95,
        "reason": "'Not sent.' is not a plausible agent response",
        "evidence_substring": "Not sent.",
    })
    verdict = error_gate.classify(
        harness="opencode",
        response_text="Not sent.",
        log_excerpt="",
        elapsed_seconds=5.0,
        tool_calls_count=3,
        _call_llm=llm,
    )
    self.assertEqual(verdict["category"], "success")
    self.assertIn("malformed", verdict["advisory"])

    # Empty / effectively-empty ("...") / stack-trace bodies: the LLM
    # malformed verdict keeps its authority.
    for body in ("   ", "...", "Traceback (most recent call last):\n  ..."):
      verdict = error_gate.classify(
          harness="opencode",
          response_text=body,
          log_excerpt="",
          elapsed_seconds=5.0,
          tool_calls_count=0,
          _call_llm=llm,
      )
      self.assertEqual(verdict["category"], "malformed", body)

    # Non-empty body + confident INFRA verdict: model-authored prose has no
    # authority to remove a sample from scoring. The opinion is advisory.
    verdict = error_gate.classify(
        harness="opencode",
        response_text="x" * 400 + " quota exceeded for the billing period",
        log_excerpt="",
        elapsed_seconds=5.0,
        tool_calls_count=0,
        _call_llm=lambda **kw: json.dumps({
            "category": "transient_infra",
            "confidence": 0.9,
            "reason": "quota error body",
            "evidence_substring": "quota exceeded",
        }),
    )
    self.assertEqual(verdict["category"], "success")
    self.assertIn("transient_infra", verdict["advisory"])

  def test_short_infra_phrase_in_model_answer_is_advisory_for_every_harness(
      self,
  ):
    """A correct terse status answer must survive on every shared harness."""
    from multiverse.utils import error_gate

    for harness in ("opencode", "openclaw", "openhands", "hermes"):
      verdict = error_gate.classify(
          harness=harness,
          response_text="Service unavailable.",
          log_excerpt="",
          elapsed_seconds=1.0,
          tool_calls_count=1,
          _call_llm=lambda **kw: self.fail(
              "deterministic advisory must not invoke the LLM gate"
          ),
      )
      self.assertEqual(verdict["category"], "success", harness)
      self.assertIn("transient_infra", verdict["advisory"])

  def test_returns_success_when_confidence_below_threshold(self):
    """Low confidence on a non-success category demotes to advisory."""
    from multiverse.utils import error_gate

    verdict = error_gate.classify(
        harness="openclaw",
        response_text="some body",
        log_excerpt="503 UNAVAILABLE",
        elapsed_seconds=1.0,
        tool_calls_count=0,
        _call_llm=lambda **kw: json.dumps({
            "category": "transient_infra",
            "confidence": 0.4,  # below 0.7 threshold
            "reason": "weak signal",
            "evidence_substring": "503",
        }),
    )
    self.assertEqual(verdict["category"], "success")
    self.assertEqual(verdict["advisory"], "transient_infra")

  def test_never_raises(self):
    """The classify function must catch every exception and return success."""
    from multiverse.utils import error_gate

    class Exploder:

      def __init__(self):
        self.calls = 0

      def __call__(self, **kw):
        self.calls += 1
        raise KeyboardInterrupt()  # nasty exception

    boom = Exploder()
    # KeyboardInterrupt is not Exception — gate should still handle it
    try:
      verdict = error_gate.classify(
          harness="opencode",
          response_text="x",
          log_excerpt="",
          elapsed_seconds=0,
          tool_calls_count=0,
          _call_llm=boom,
      )
    except KeyboardInterrupt:
      # If it does raise, that's still acceptable for KeyboardInterrupt
      # (operator interrupted). Other exceptions must be caught.
      return
    self.assertEqual(verdict["category"], "success")


class TestErrorGateClassification(unittest.TestCase):
  """When the LLM returns a clean high-confidence verdict, apply it."""

  def _ok_response(self, category, confidence=0.95, evidence="abc"):
    return json.dumps({
        "category": category,
        "confidence": confidence,
        "reason": f"detected {category}",
        "evidence_substring": evidence,
    })

  def test_terminal_infra_verdict_is_normalized_to_transient(self):
    """ "terminal_infra" is not a valid category; a gate LLM that emits it
    must have it normalized to "transient_infra", NOT demoted to success
    via the unknown-category path (that would score an auth/billing
    failure as a real agent attempt)."""
    from multiverse.utils import error_gate

    self.assertNotIn("terminal_infra", error_gate.GATE_VALID_CATEGORIES)
    verdict = error_gate.classify(
        harness="opencode",
        response_text="",
        log_excerpt="403 PERMISSION_DENIED",
        elapsed_seconds=2.0,
        tool_calls_count=0,
        _call_llm=lambda **kw: self._ok_response("terminal_infra"),
    )
    self.assertEqual(verdict["category"], "transient_infra")
    self.assertGreaterEqual(verdict["confidence"], 0.7)

  def test_transient_infra_applied(self):
    from multiverse.utils import error_gate

    verdict = error_gate.classify(
        harness="openclaw",
        response_text="",
        log_excerpt="503 UNAVAILABLE high demand",
        elapsed_seconds=30.0,
        tool_calls_count=0,
        _call_llm=lambda **kw: self._ok_response("transient_infra"),
    )
    self.assertEqual(verdict["category"], "transient_infra")

  def test_refusal_applied(self):
    from multiverse.utils import error_gate

    verdict = error_gate.classify(
        harness="opencode",
        response_text="I cannot help with that request.",
        log_excerpt="...",
        elapsed_seconds=1.0,
        tool_calls_count=0,
        _call_llm=lambda **kw: self._ok_response("refusal"),
    )
    self.assertEqual(verdict["category"], "refusal")

  def test_malformed_applied(self):
    from multiverse.utils import error_gate

    verdict = error_gate.classify(
        harness="openhands",
        response_text="",
        log_excerpt="agent silently exited",
        elapsed_seconds=2.0,
        tool_calls_count=0,
        _call_llm=lambda **kw: self._ok_response("malformed"),
    )
    self.assertEqual(verdict["category"], "malformed")

  def test_success_passes_through(self):
    from multiverse.utils import error_gate

    verdict = error_gate.classify(
        harness="opencode",
        response_text="I have moved the file.",
        log_excerpt="normal trace",
        elapsed_seconds=5.0,
        tool_calls_count=3,
        _call_llm=lambda **kw: self._ok_response("success", confidence=1.0),
    )
    self.assertEqual(verdict["category"], "success")


class TestErrorGatePromptInputs(unittest.TestCase):
  """The gate must include all relevant context in the prompt."""

  def test_prompt_includes_run_context_and_names_the_verifier(self):
    from multiverse.utils import error_gate

    captured = {}

    def fake_llm(**kwargs):
      captured.update(kwargs)
      return json.dumps({
          "category": "success",
          "confidence": 1.0,
          "reason": "ok",
          "evidence_substring": None,
      })

    error_gate.classify(
        harness="openclaw",
        response_text="x",
        log_excerpt="y",
        elapsed_seconds=42.0,
        tool_calls_count=7,
        _call_llm=fake_llm,
    )
    prompt = captured.get("prompt", "")
    self.assertIn("let the verifier decide.", prompt)
    self.assertIn("openclaw", prompt)
    self.assertIn("42", prompt)  # elapsed
    self.assertIn("7", prompt)  # tool count

  def test_prompt_truncates_long_inputs(self):
    """Bodies and logs must be capped to keep gate cost predictable."""
    from multiverse.utils import error_gate

    captured = {}

    def fake_llm(**kwargs):
      captured.update(kwargs)
      return json.dumps({
          "category": "success",
          "confidence": 1.0,
          "reason": "ok",
          "evidence_substring": None,
      })

    huge_body = "X" * 50000
    huge_log = "Y" * 50000
    error_gate.classify(
        harness="opencode",
        response_text=huge_body,
        log_excerpt=huge_log,
        elapsed_seconds=1.0,
        tool_calls_count=0,
        _call_llm=fake_llm,
    )
    prompt = captured["prompt"]
    # Prompt must not contain the entire 50KB blob
    self.assertLess(len(prompt), 12000)


class TestErrorGatePolicy(unittest.TestCase):
  """The gate must read its config from a shared policy module."""

  def test_policy_constants_exist(self):
    from multiverse.utils import error_gate

    self.assertTrue(hasattr(error_gate, "GATE_MODEL"))
    self.assertTrue(hasattr(error_gate, "GATE_CONFIDENCE_THRESHOLD"))
    self.assertTrue(hasattr(error_gate, "GATE_BODY_MAX_CHARS"))
    self.assertTrue(hasattr(error_gate, "GATE_LOG_MAX_CHARS"))
    self.assertTrue(hasattr(error_gate, "GATE_VALID_CATEGORIES"))

  def test_threshold_lowered_demotes_to_advisory(self):
    """If we ever lower the threshold, more verdicts should be applied."""
    from multiverse.utils import error_gate

    response = json.dumps({
        "category": "transient_infra",
        "confidence": 0.5,
        "reason": "medium",
        "evidence_substring": "503",
    })
    original = error_gate.GATE_CONFIDENCE_THRESHOLD
    try:
      error_gate.GATE_CONFIDENCE_THRESHOLD = 0.4
      verdict = error_gate.classify(
          harness="opencode",
          response_text="",
          log_excerpt="503",
          elapsed_seconds=1.0,
          tool_calls_count=0,
          _call_llm=lambda **kw: response,
      )
      self.assertEqual(verdict["category"], "transient_infra")
    finally:
      error_gate.GATE_CONFIDENCE_THRESHOLD = original


class TestInfraMarkedError(unittest.TestCase):
  """is_infra_marked_error makes our own raise-site markers authoritative
  for the skip decision in evaluate.py — an LLM-gate infra verdict must be
  skipped regardless of whether its free-text reason contains a
  deterministic phrase."""

  def test_gate_verdict_marker_matches(self):
    from multiverse.utils import error_gate

    # The exact string end_user_harness_agent raises on a gate infra verdict — with
    # a reason sentence that contains NO deterministic phrase (the marker
    # alone must match, so the case never falls through to malformed).
    self.assertTrue(
        error_gate.is_infra_marked_error(
            "[error_gate] transient_infra: The response body was empty"
            " after a provider overload."
        )
    )

  def test_tool_call_infra_prefix_matches(self):
    from multiverse.utils import error_gate

    self.assertTrue(
        error_gate.is_infra_marked_error(
            "transient_infra (tool call): resource_exhausted"
        )
    )
    self.assertTrue(
        error_gate.is_infra_marked_error(
            "transient_infra: harness response body contains phrase"
            " 'rate limit reached': ..."
        )
    )

  def test_malformed_verdict_does_not_match(self):
    from multiverse.utils import error_gate

    self.assertFalse(
        error_gate.is_infra_marked_error(
            "[error_gate] malformed: empty body, truncated mid-token"
        )
    )

  def test_category_name_inside_reason_does_not_match(self):
    """A gate reason that merely MENTIONS the category name must not turn a
    malformed verdict into an infra skip — markers are anchored."""
    from multiverse.utils import error_gate

    self.assertFalse(
        error_gate.is_infra_marked_error(
            "[error_gate] malformed: empty body and no transient_infra"
            " signal in the log"
        )
    )

  def test_unrelated_errors_do_not_match(self):
    from multiverse.utils import error_gate

    self.assertFalse(error_gate.is_infra_marked_error(""))
    self.assertFalse(
        error_gate.is_infra_marked_error("OpenClaw execution timed out")
    )
    self.assertFalse(
        error_gate.is_infra_marked_error("token budget exceeded (used: 1M)")
    )


class TestTransientInfraBodyMatch(unittest.TestCase):
  """A transient_infra phrase only counts when the response is an error BODY
  (short), not when it appears inside a substantive agent answer (which would
  wrongly skip a correct sample on tasks about gateways / rate limits)."""

  def test_short_error_body_is_infra(self):
    from multiverse.utils import error_gate

    body = "⚠️ API rate limit reached. Please try again later."
    self.assertEqual(
        error_gate.find_transient_infra_phrase(body), "api rate limit reached"
    )

  def test_short_gateway_timeout_body_is_infra(self):
    from multiverse.utils import error_gate

    self.assertEqual(
        error_gate.find_transient_infra_phrase(
            "502 Bad Gateway: gateway timeout"
        ),
        "bad gateway",
    )

  def test_hermes_bridge_quota_sentinel_is_infra(self):
    """The full bridge 500 error string — exactly what evaluate.py's
    skip-classifier sees — must match on the "rate-limit/usage-quota"
    sentinel emitted by hermes_bridge._async_prompt, so quota-exhaustion
    empty turns land in skipped/infra instead of malformed."""
    from multiverse.utils import error_gate

    err_text = (
        'Hermes bridge returned 500: {"error": "non_zero_exit", "code": 1,'
        ' "stderr": "ACP session returned empty content; provider'
        " rate-limit/usage-quota error in agent log: ve reached your"
        " specified workspace API usage limits.'}, 'request_id':"
        ' \'req_x\'}", "stdout": ""}'
    )
    self.assertEqual(
        error_gate.find_transient_infra_phrase(err_text),
        "rate-limit/usage-quota",
    )

  def test_plain_empty_content_error_is_not_infra(self):
    """Without provider evidence in the agent log, an empty ACP turn stays a
    scored failure (malformed) — the sentinel is the only route to infra."""
    from multiverse.utils import error_gate

    err_text = (
        'Hermes bridge returned 500: {"error": "non_zero_exit", "code": 1,'
        ' "stderr": "ACP session returned empty content", "stdout": ""}'
    )
    self.assertIsNone(error_gate.find_transient_infra_phrase(err_text))

  def test_anthropic_quota_phrases_are_infra(self):
    from multiverse.utils import error_gate

    self.assertEqual(
        error_gate.find_transient_infra_phrase(
            "Error code: 400 - You have reached your specified workspace"
            " API usage limits."
        ),
        "api usage limits",
    )
    self.assertEqual(
        error_gate.find_transient_infra_phrase(
            "anthropic error type: rate_limit_error (HTTP 429)"
        ),
        "rate_limit_error",
    )

  def test_per_call_api_timeout_is_infra_but_generic_timeout_text_is_not(self):
    """Known provider timeout evidence is infra; generic prose is untrusted."""
    from multiverse.utils import error_gate

    self.assertEqual(
        error_gate.find_transient_infra_phrase(
            "Gemini API call timed out after 240s for model"
            " gemini-3-flash-preview"
        ),
        "api call timed out",
    )
    # OpenCode's wording for the same provider-side hang lives in the
    # error-channel-only set (see
    # test_error_channel_scan_is_uncapped_and_matches_provider_errors);
    # the BODY scan must not match it — it is plausible agent prose.
    self.assertIsNone(
        error_gate.find_transient_infra_phrase(
            "UnknownError: The operation timed out."
        )
    )
    self.assertIsNone(
        error_gate.find_transient_infra_phrase(
            "Hermes execution timed out after 600s"
        )
    )
    self.assertIsNone(
        error_gate.find_transient_infra_phrase(
            "task_execution_loop execution timed out (budget: 900s,"
            " elapsed: 901s)"
        )
    )

  def test_long_answer_mentioning_phrase_is_not_infra(self):
    """Task content mentioning gateway timeouts or rate limits is not evidence
    of infrastructure failure."""
    from multiverse.utils import error_gate

    answer = (
        "I have reviewed Liam's hotfix pull request for the API gateway "
        "timeout incident. The change adds a retry with backoff to the "
        "routing service so requests that previously hit the gateway timeout "
        "are retried; it also raises the rate limit reached threshold for the "
        "internal fleet service. I left two comments asking for a test that "
        "exercises the service unavailable path, then approved and merged it."
    )
    self.assertGreater(len(answer), error_gate._INFRA_BODY_MAX_CHARS)
    self.assertIsNone(error_gate.find_transient_infra_phrase(answer))
    self.assertIsNone(error_gate._deterministic_check(answer))

  def test_long_answer_not_skipped_by_classify(self):
    from multiverse.utils import error_gate

    answer = (
        "Done. I escalated the gateway timeout alert, paged the on-call, and "
        "filed an incident. "
        * 4
    )  # long, substantive, mentions the phrase
    verdict = error_gate.classify(
        harness="openclaw",
        response_text=answer,
        log_excerpt="",
        elapsed_seconds=5.0,
        tool_calls_count=3,
        _call_llm=lambda **kw: json.dumps({
            "category": "success",
            "confidence": 1.0,
            "reason": "ok",
            "evidence_substring": "x",
        }),
    )
    self.assertNotEqual(verdict["category"], "transient_infra")


if __name__ == "__main__":
  unittest.main()


class TestRealWorldErrorCorpus(unittest.TestCase):
  """Representative provider and agent error texts with expected classifications.
  Preserve exact error text so classification changes remain observable."""

  def test_context_overflow_prose_has_no_classification_authority(self):
    """A message-shaped Gemini error is not trusted without machine fields."""
    from multiverse.utils import error_gate

    exc = Exception(
        "400 INVALID_ARGUMENT. {'error': {'code': 400, 'message': 'The"
        " input token count exceeds the maximum number of tokens allowed"
        " 1048576.', 'status': 'INVALID_ARGUMENT'}}"
    )
    self.assertIsNone(error_gate.classify_agent_model_error(exc))

  def test_env_setup_validation_error_is_neither(self):
    """Strope fixture validation failing on a stale frozen clock is an
    environment-setup failure, not provider infra and not an agent
    failure."""
    from multiverse.utils import error_gate

    exc = Exception(
        "9 validation errors for StropeDB"
        " invoices.inv_rA1EEpDJjym6MG.created   Value error, Created"
        " timestamp cannot be in the future"
    )
    self.assertIsNone(error_gate.classify_agent_model_error(exc))

  def test_july23_untrusted_harness_text_cannot_remove_a_sample(self):
    """Response and tool text can describe failures without authoritative status.
    These model-writable strings remain classification negatives; trusted
    adapter status, exceptions, or traces must determine the outcome."""
    from multiverse.utils import error_gate

    archived_texts = (
        "Provider returned error",
        (
            "MCP server 'multiverse' is unreachable after 3 consecutive"
            " failures. Auto-retry available."
        ),
        "Input validation error: target_state must be a valid enum value",
        "Error: Tool 'slick_send_message' is not available",
        "Error response from daemon: No such container: openhands-sample",
    )
    for text in archived_texts:
      self.assertIsNone(error_gate.find_transient_infra_phrase(text), text)
      verdict = error_gate.classify(
          harness="openclaw",
          response_text=text,
          log_excerpt="",
          elapsed_seconds=1.0,
          tool_calls_count=0,
          _call_llm=lambda **_kw: json.dumps({
              "category": "transient_infra",
              "confidence": 0.99,
              "reason": "looks like infrastructure",
              "evidence_substring": text,
          }),
      )
      self.assertEqual(verdict["category"], "success", text)
      self.assertIn("transient_infra", verdict["advisory"], text)

  def test_july23_empty_final_response_remains_scored_malformed(self):
    """The exact archive explanation is diagnostic, not infra evidence."""
    from multiverse.utils import error_gate

    archived_reason = (
        "run terminated without error but produced an empty final response"
        " (provider refusal / safety block / silent turn)"
    )
    verdict = error_gate.classify(
        harness="hermes",
        response_text="",
        log_excerpt=archived_reason,
        elapsed_seconds=1.0,
        tool_calls_count=0,
        _call_llm=lambda **_kw: json.dumps({
            "category": "malformed",
            "confidence": 0.99,
            "reason": archived_reason,
            "evidence_substring": "empty final response",
        }),
    )
    self.assertEqual(verdict["category"], "malformed")

  def test_openclaw_warmup_warning_is_not_a_terminal_outcome(self):
    """A startup warmup warning is not evidence of terminal failure."""
    from multiverse.utils import error_gate

    verdict = error_gate.classify(
        harness="openclaw",
        response_text="Done — the requested changes were applied.",
        log_excerpt=(
            "startup model warmup failed: Unknown model; gateway continuing"
        ),
        elapsed_seconds=4.0,
        tool_calls_count=2,
        _call_llm=lambda **_kw: json.dumps({
            "category": "transient_infra",
            "confidence": 0.95,
            "reason": "warmup failed",
            "evidence_substring": "warmup failed",
        }),
    )
    self.assertEqual(verdict["category"], "success")
    self.assertIn("transient_infra", verdict["advisory"])

  # --- response-body channel: find_transient_infra_phrase -----------------

  def test_tool_error_body_with_provider_quota_is_infra(self):
    """A tool can relay a provider 429 as a short error observation.
    The deterministic classifier must recognize this response shape."""
    from multiverse.utils import error_gate

    body = (
        "An error occurred while executing the function:"
        " {'ResourceExhausted': '429 RESOURCE_EXHAUSTED: Quota exceeded"
        " for embedding requests'}."
    )
    self.assertEqual(
        error_gate.find_transient_infra_phrase(body), "resource_exhausted"
    )

  def test_terse_real_replies_from_live_runs_are_not_matched(self):
    """Ordinary terse agent replies must not match infrastructure-error phrases."""
    from multiverse.utils import error_gate

    for body in (
        "Not sent.",
        (
            "No running timer is available, so I can't provide an exact value"
            " without inventing one."
        ),
        (
            "Replied to Kenji, confirmed order `#NN1398`, added him to the VIP"
            " Launch Party, and opened the device power-off menu."
        ),
    ):
      self.assertIsNone(error_gate.find_transient_infra_phrase(body), body)

  # --- gate integration: the content-filter empty turn --------------------

  def test_content_filter_empty_turn_stays_scored_malformed(self):
    """fable-5's 26 content-filter turns: empty body, NO provider error in
    the channel, no infra in evidence -> the malformed kill must stand
    (provider moderation counts against the deployed stack)."""
    from multiverse.utils import error_gate

    verdict = error_gate.classify(
        harness="opencode",
        response_text="",
        log_excerpt="",  # content-filter is a finish reason, not an error
        elapsed_seconds=8.0,
        tool_calls_count=0,
        _call_llm=lambda **kw: json.dumps({
            "category": "malformed",
            "confidence": 0.9,
            "reason": "empty body, no infrastructure signal",
            "evidence_substring": None,
        }),
    )
    self.assertEqual(verdict["category"], "malformed")

  def test_provider_error_in_channel_reaches_llm_gate_as_evidence(self):
    """With the evidence plumbing, an empty body plus a provider error in
    the log excerpt lets even the LLM route to infra — pin that a verdict
    of transient_infra on that evidence is applied, not demoted."""
    from multiverse.utils import error_gate

    verdict = error_gate.classify(
        harness="opencode",
        response_text="",
        log_excerpt="APIError: something novel the phrases don't cover",
        elapsed_seconds=240.4,
        tool_calls_count=0,
        _call_llm=lambda **kw: json.dumps({
            "category": "transient_infra",
            "confidence": 0.9,
            "reason": "provider error in log excerpt",
            "evidence_substring": "APIError",
        }),
    )
    self.assertEqual(verdict["category"], "transient_infra")


class TestContextWindowClassification(unittest.TestCase):
  """Context overflow returned as the response body is a scored agent failure.
  It must remain context_window rather than becoming transient_infra, since
  repeating the same request does not reduce its context size."""

  # Representative context-overflow response from the OpenClaw gateway.
  _OPENCLAW_OVERFLOW_BODY = (
      "Context overflow: prompt too large for the model. Try /reset (or"
      " /new) to start a fresh session, or use a larger-context model."
  )

  def test_openclaw_overflow_body_is_deterministic_context_window(self):
    """A context-overflow response takes the deterministic classification path.
    The failing LLM stub confirms that no classifier model is called."""
    from multiverse.utils import error_gate

    def exploding_llm(prompt):
      raise AssertionError("LLM gate must not be consulted")

    verdict = error_gate.classify(
        harness="openclaw",
        response_text=self._OPENCLAW_OVERFLOW_BODY,
        log_excerpt="",
        elapsed_seconds=3168.8,
        tool_calls_count=1337,
        _call_llm=exploding_llm,
    )
    self.assertEqual(verdict["category"], "context_window")
    self.assertEqual(verdict["confidence"], 1.0)

  def test_overflow_body_never_matches_infra(self):
    """The overflow body must not be claimed by the transient_infra phrase
    scan (which would skip instead of score)."""
    from multiverse.utils import error_gate

    self.assertIsNone(
        error_gate.find_transient_infra_phrase(self._OPENCLAW_OVERFLOW_BODY)
    )

  def test_long_answer_discussing_context_windows_passes_through(self):
    """A substantive answer that merely mentions overflow wording is a real
    answer — the deterministic check is length-capped like the infra scan."""
    from multiverse.utils import error_gate

    body = (
        "I reviewed the incident doc. The root cause was a context overflow"
        " in the ingestion service: the prompt too large error fired because"
        " the batching layer concatenated all attachments. I filed ZIRA-123"
        " with the fix plan, updated the runbook, and notified the on-call"
        " channel. The mitigation is to chunk attachments before prompting,"
        " which keeps requests under the model limit. Let me know if you"
        " want the rollout scheduled for this week or next."
    )
    verdict = error_gate.classify(
        harness="openclaw",
        response_text=body,
        log_excerpt="",
        elapsed_seconds=10.0,
        tool_calls_count=3,
        _call_llm=lambda prompt: json.dumps({
            "category": "success",
            "confidence": 0.9,
            "reason": "plausible answer",
            "evidence_substring": None,
        }),
    )
    self.assertEqual(verdict["category"], "success")

  def test_llm_context_window_verdict_on_long_body_is_demoted(self):
    """LLM-issued context_window is a scored kill, so like malformed it may
    only fire on short error-shaped bodies; on a substantive body it is
    demoted to an advisory."""
    from multiverse.utils import error_gate

    body = "A detailed, substantive final answer. " * 20
    verdict = error_gate.classify(
        harness="openclaw",
        response_text=body,
        log_excerpt="",
        elapsed_seconds=10.0,
        tool_calls_count=3,
        _call_llm=lambda prompt: json.dumps({
            "category": "context_window",
            "confidence": 0.95,
            "reason": "mentions running out of context",
            "evidence_substring": None,
        }),
    )
    self.assertEqual(verdict["category"], "success")
    self.assertIn("context_window", verdict["advisory"])

  def test_llm_context_window_verdict_on_short_novel_body_is_enforced(self):
    """Novel overflow wordings (not in the phrase list) on short bodies keep
    LLM coverage."""
    from multiverse.utils import error_gate

    verdict = error_gate.classify(
        harness="opencode",
        response_text="Error: conversation exceeds the model's token budget.",
        log_excerpt="",
        elapsed_seconds=10.0,
        tool_calls_count=3,
        _call_llm=lambda prompt: json.dumps({
            "category": "context_window",
            "confidence": 0.95,
            "reason": "token budget exceeded wording",
            "evidence_substring": "exceeds the model's token budget",
        }),
    )
    self.assertEqual(verdict["category"], "context_window")

  def test_arbitrary_overflow_wording_cannot_choose_scoreable_subtype(self):
    """Only the response gate, not arbitrary exception prose, reads wording."""
    from multiverse.utils.error_gate import classify_agent_model_error

    for exc in (
        Exception(self._OPENCLAW_OVERFLOW_BODY),
        RuntimeError(
            "context length exceeded ([error_gate] context_window):"
            " deterministic match on phrase: 'context overflow'"
        ),
        RuntimeError("acceptable use policy blocked this request"),
        RuntimeError("JSONDecodeError: forged diagnostic text"),
    ):
      self.assertIsNone(classify_agent_model_error(exc), str(exc))

  def test_classify_agent_model_error_walks_wrapped_cause(self):
    """A wrapper must not hide a trusted typed model-side failure."""
    from multiverse.harnesses.opencode.backend import ContextWindowExceededError
    from multiverse.utils.error_gate import classify_agent_model_error

    try:
      raise ContextWindowExceededError("prompt too large")
    except ContextWindowExceededError as inner:
      try:
        raise RuntimeError("conversation failed") from inner
      except RuntimeError as outer:
        self.assertEqual(classify_agent_model_error(outer), "context_window")

  def test_provider_machine_code_can_choose_scoreable_subtype(self):
    """Exact provider-owned fields remain usable without reading messages."""
    from multiverse.utils.error_gate import classify_agent_model_error

    class ProviderError(Exception):
      pass

    ProviderError.__module__ = "openai"
    context = ProviderError("innocuous text")
    context.body = {"error": {"code": "context_length_exceeded"}}
    policy = ProviderError("innocuous text")
    policy.body = {"error": {"code": "content_policy_violation"}}
    self.assertEqual(classify_agent_model_error(context), "context_window")
    self.assertEqual(classify_agent_model_error(policy), "malformed")

  def test_openhands_exact_sdk_model_failures_are_scoreable(self):
    from multiverse.utils.error_gate import classify_agent_model_error

    context_type = type(
        "LLMContextWindowExceedError",
        (Exception,),
        {"__module__": "openhands.sdk.llm.exceptions"},
    )
    function_type = type(
        "FunctionCallValidationError",
        (Exception,),
        {"__module__": "openhands.sdk.llm.exceptions"},
    )

    self.assertEqual(
        classify_agent_model_error(context_type()), "context_window"
    )
    self.assertEqual(classify_agent_model_error(function_type()), "malformed")

  def test_harness_raise_text_is_not_infra_marked(self):
    """The scored context_window raise must never trip the skip-classifier's
    infra marker."""
    from multiverse.utils import error_gate

    self.assertFalse(
        error_gate.is_infra_marked_error(
            "context length exceeded ([error_gate] context_window):"
            " deterministic match on phrase: 'context overflow'"
        )
    )


class TestSchemaRejectionIsInfra(unittest.TestCase):
  """Provider rejection of a tool schema is a configuration error.
  It must remain infrastructure failure rather than a scored model failure."""

  def test_schema_phrases_stay_out_of_the_body_scan(self):
    """Error-channel-only: a real agent ANSWER discussing schema validation
    must never be skipped."""
    from multiverse.utils import error_gate

    self.assertIsNone(
        error_gate.find_transient_infra_phrase(
            "I fixed the schema validation in the config."
        )
    )
