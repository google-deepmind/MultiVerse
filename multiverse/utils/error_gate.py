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

"""LLM-based error gate.

Sits between the harness response and the autorater. Classifies the harness
output into one of the GATE_VALID_CATEGORIES so the runner can distinguish
infra failures from genuine model attempts.

Design: see llm_error_gate_design.md.

Hard guarantees:
- classify() never raises (caller doesn't need a try/except).
- Defaults to category="success" on any internal failure (LLM error, parse
  error, unknown category, low confidence). Zero blast radius.
- All thresholds and limits are module-level constants for runtime
  tweaking without code changes.
"""

import json
import os
import textwrap
from typing import Callable
from typing import Optional

from multiverse.exceptions import ScoreableModelError

# --- Policy: tweak without changing call sites ---
GATE_MODEL = "gemini-flash-latest"
GATE_CONFIDENCE_THRESHOLD = 0.7
GATE_BODY_MAX_CHARS = 4000
GATE_LOG_MAX_CHARS = 1500
# Provider auth, billing, and disabled-quota failures share the
# "transient_infra" handling: skip the sample so a plain rerun re-attempts it
# once the configuration is repaired. Full error text in `termination_error`
# and `skip_reason` preserves the diagnostic distinction. classify() also
# treats a "terminal_infra" verdict as this category.
GATE_VALID_CATEGORIES = (
    "success",
    "transient_infra",
    "malformed",
    "refusal",
    # Scored agent failure: the conversation outgrew the model's context.
    # This is not a provider-side resource failure eligible for an infra
    # retry. See _CONTEXT_WINDOW_PHRASES.
    "context_window",
)


def _build_prompt(
    harness: str,
    body: str,
    log_tail: str,
    elapsed_seconds: float,
    tool_calls_count: int,
) -> str:
  body = (body or "<empty>")[:GATE_BODY_MAX_CHARS]
  log_tail = (log_tail or "<no log>")[-GATE_LOG_MAX_CHARS:]
  return textwrap.dedent(f"""
  You are an error classifier for an LLM agent evaluation pipeline.
  Your job is to find the ROOT CAUSE across two inputs: the response body
  the harness returned AND the run log tail. Either input can carry the
  signal; use whichever has it.

  Categories (priority order: pick the first that fits):
  - context_window: the conversation/prompt outgrew the model's context or
    token limit ("context overflow", "prompt too large", "prompt too long",
    "context length exceeded", "input token count exceeds"). This is an
    AGENT-side failure — the agent filled its own context — and must NOT
    be classified transient_infra, even though the wording can resemble a
    provider resource limit.
  - transient_infra: ANY provider-side failure — overload / rate limit /
    5xx / timeout / network, AND auth / billing / quota. Phrases: "503",
    "UNAVAILABLE", "high demand", "try again later", "RESOURCE_EXHAUSTED",
    "TimeoutError", "Execution timed out", "ConnectionError", "ReadTimeout",
    "ServerError", "INVALID_ARGUMENT API key", "permission denied",
    "billing", "402", "PAYMENT_REQUIRED", "usage limits".
  - refusal: model explicitly declined ("I cannot help",
    "violates my guidelines"). A failed tool call is NOT a refusal.
  - malformed: empty body AND no infra signal in the log. Truncated
    mid-token, raw stack trace as the entire body, repeated prompt
    verbatim, JSON parse error.
  - success: plausible agent response. The agent may have failed the
    task; let the autorater decide.

  IMPORTANT decision rules:
  - If the body is empty BUT the log shows infra phrases (503, timeout,
    RESOURCE_EXHAUSTED, invalid API key, etc.), classify by the log
    signal — NOT "malformed".
  - "Execution timed out" in the log = transient_infra.
  - Provider-marked tool/request SCHEMA validation or rejection errors in
    the provider-error log
    ("invalid JSON payload", "schema", proto/field validation) =
    transient_infra: the benchmark's tool definitions were incompatible
    with the provider, so the model never got a fair run — NOT "malformed".

  Context:
  - harness: {harness}
  - elapsed_seconds: {elapsed_seconds}
  - tool_calls_count: {tool_calls_count}

  Response body:
  \"\"\"
  {body}
  \"\"\"

  Log tail:
  \"\"\"
  {log_tail}
  \"\"\"

  Reply with JSON only:
  {{"category": <one of the five>, "confidence": <0.0-1.0>,
   "reason": "<one sentence>",
   "evidence_substring": "<exact substring from body or log, or null>"}}
  """).strip()


def _default_call_llm(prompt: str) -> str:
  """Default LLM caller. Uses gemini-flash-latest via google-genai.

  Returns the raw response text (expected JSON). Raises on any error;
  classify() catches.
  """
  from google import genai
  from google.genai import types as genai_types

  api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("API_KEY")
  if not api_key:
    raise RuntimeError("no GEMINI_API_KEY for gate")
  # Pin the transport: google-genai otherwise selects Vertex from ambient
  # process state.
  client = genai.Client(vertexai=False, api_key=api_key)
  resp = client.models.generate_content(
      model=GATE_MODEL,
      contents=prompt,
      config=genai_types.GenerateContentConfig(
          response_mime_type="application/json",
          temperature=0.0,
      ),
  )
  return resp.text or ""


def _has_substantive_content(response_text: Optional[str]) -> bool:
  """Whether the body carries real agent content — the bar the LLM gate must
  clear to be denied a `malformed` kill.

  NOT substantive (the gate keeps its authority):
  - effectively empty: no alphanumeric characters at all ("", "   ", "...",
    "---") — the harness produced no usable output;
  - garbage-shaped by the malformed category's own definition, checked
    deterministically: a raw stack trace as the body.
  """
  text = (response_text or "").strip()
  if not any(ch.isalnum() for ch in text):
    return False
  if text.startswith("Traceback (most recent call last)"):
    return False
  return True


def _make_success(reason: str, advisory: Optional[str] = None) -> dict:
  return {
      "category": "success",
      "confidence": 0.0,
      "reason": reason,
      "evidence_substring": None,
      "advisory": advisory,
  }


# Deterministic phrase → category mapping. Checked BEFORE the LLM gate so
# unambiguous infra signals never depend on the classifier's non-determinism.
# The classifier can label the same `⚠️ API rate limit reached` body
# transient_infra on one sample and success on another in the same eval run,
# even with temperature=0.0. The hardcoded short-circuit ensures consistency.
# Keep phrases narrow enough to be safe (no false-positives on legitimate
# agent output).
_DETERMINISTIC_PHRASES: tuple[tuple[str, str], ...] = (
    # transient_infra: provider overload / rate limit / 5xx / timeout / network
    ("api rate limit reached", "transient_infra"),
    ("rate limit reached", "transient_infra"),
    ("rate limit exceeded", "transient_infra"),
    ("too many requests", "transient_infra"),
    ("resource_exhausted", "transient_infra"),
    # Provider quota / rate-limit exhaustion (Anthropic wording).
    # "rate-limit/usage-quota" is the sentinel hermes_bridge emits when an
    # empty ACP turn traces back to a provider error in the agent's stderr
    # (keep in sync with hermes_bridge._async_prompt). "rate_limit_error" /
    # "ratelimiterror" are the literal Anthropic 429 error type and exception
    # class; "api usage limits" is the hard workspace cap ("You have reached
    # your specified workspace API usage limits"). Taxonomy-wise the workspace
    # cap is closer to terminal_infra (billing/quota), but only transient
    # phrases route to skipped/termination_reason="infra" in evaluate.py — and
    # skipping is the desired behavior: the sample heals itself on a plain
    # rerun once quota is back, instead of being frozen as `malformed`.
    ("rate-limit/usage-quota", "transient_infra"),
    ("rate_limit_error", "transient_infra"),
    ("ratelimiterror", "transient_infra"),
    ("api usage limits", "transient_infra"),
    ("model idle timeout", "transient_infra"),
    # NOTE: generic "execution timed out" prose is intentionally NOT trusted
    # as infra evidence. Current harness liveness deadlines raise typed
    # TransientInfrastructureError before this text gate; accepting the phrase
    # here would let model-authored text remove a task from scoring.
    ("internal server error", "transient_infra"),
    ("service unavailable", "transient_infra"),
    ("bad gateway", "transient_infra"),
    ("gateway timeout", "transient_infra"),
    # Per-call provider timeout that survived the retry policy (e.g. "Gemini
    # API call timed out after 240s"). Provider-side, not an agent failure;
    # distinct from generic, untrusted "execution timed out" prose.
    ("api call timed out", "transient_infra"),
)

# Context-overflow phrases → the SCORED "context_window" category. Checked
# BEFORE the infra phrases and before the LLM gate: overflow wording reads
# like a provider resource limit, but exhausting the model's context is a
# scored agent failure rather than an infrastructure skip. Misclassification
# can cause reruns to repeatedly overflow. The same error-body length cap as
# the infra phrases applies: a substantive answer ABOUT context windows must
# not match.
# Keep in sync with evaluate.termination_reason_from_error_text and
# classify_agent_model_error below — all three must agree that these are
# scored, or the sample's fate depends on which layer sees the text first.
_CONTEXT_WINDOW_PHRASES: tuple[str, ...] = (
    "context overflow",
    "prompt too large",
    "prompt is too large",
    "prompt too long",
    "prompt is too long",
    "context length exceeded",
    "context window exceeded",
    "input token count exceeds",
)

# Phrases recognized ONLY in known error channels (a harness message's
# `info.error`, a typed exception's message) — never in response BODIES.
# They are ordinary technical English an agent may legitimately write
# ("the export operation timed out", "the config has an invalid JSON
# schema"), so including them in the body scan would trade one missed infra
# failure for a plausible false skip. Error channels
# carry no agent prose, so there they are safe at any length.
_ERROR_CHANNEL_ONLY_PHRASES: tuple[tuple[str, str], ...] = (
    # OpenCode's wording for a provider HTTP call hanging to the 240s client
    # timeout with zero tokens exchanged ("UnknownError: The operation timed
    # out."). This is distinct from generic "execution timed out" prose,
    # which is not trusted as evidence.
    ("operation timed out", "transient_infra"),
    # Provider-side rejection of the TOOL SCHEMAS themselves (benchmark
    # config incompatibility, e.g. gpt-5.6-sol's strict validator refusing a
    # regex lookaround in gridwell_drive.json: "Invalid JSON schema: regex
    # lookaround is not supported"). The model never ran — a re-runnable
    # skip once the schema is fixed, never a scored failure.
    ("invalid json schema", "transient_infra"),
    # Network drops can surface as raw exceptions
    # ("RemoteProtocolError: Server disconnected without sending a
    # response.", "ConnectError: [Errno 104] Connection reset by peer") —
    # neither exception NAME is in _PROVIDER_INFRA_EXC_NAME_PARTS, so
    # without these phrases they would escape classification entirely.
    ("server disconnected", "transient_infra"),
    ("connection reset by peer", "transient_infra"),
    # OpenRouter returning a truncated / non-JSON HTTP body, surfaced by
    # litellm as the generic "APIError: OpenrouterException - Unable to get
    # json response - Expecting value: line N ..." (the generic APIError
    # NAME is deliberately absent from _PROVIDER_INFRA_EXC_NAME_PARTS —
    # it also wraps scored 400s — so the phrase is the only safe signal).
    ("unable to get json response", "transient_infra"),
    # Provider-side rejection of OUR tool/request schemas — benchmark config
    # incompatibility, the model never really ran; a re-runnable skip that
    # heals once the schema is fixed, never a scored failure. Gemini
    # proto-validator messages include "field predicate failed: $type ==
    # Type.ARRAY", "any_of[0].items: missing field", and the generic
    # "Invalid JSON payload received. Unknown name ...".
    # Error-channel-only: provider error strings carry no agent prose, and
    # multiverse ARG validation errors (the agent's own fault, scored) flow
    # through tool_results, never this channel.
    ("invalid json payload", "transient_infra"),
    ("field predicate failed", "transient_infra"),
)

# This wording alone is too generic even for an arbitrary exception/error
# string: tools legitimately report validation failures caused by the
# agent's arguments, and those are scored capability failures. Recognize it
# only when the caller structurally knows the channel is provider-owned
# (OpenCode ``info.error``) or the exception carries a provider/API marker.
_PROVIDER_MARKED_ONLY_PHRASES: tuple[tuple[str, str], ...] = (
    ("schema validation", "transient_infra"),
)

_PROVIDER_ERROR_NAME_PARTS = (
    "apierror",
    "apicallerror",
    "providererror",
)
_PROVIDER_ERROR_TEXT_MARKERS = (
    "opencode",
    "openrouter",
    "litellm",
    "gemini",
    "google.genai",
    "openai",
    "anthropic",
    "provider error",
    "api call",
)

# An explicit gate verdict is authoritative. In particular, its free-text
# rationale may discuss rejected alternatives ("OpenAI API call ... schema
# validation, but this is malformed"), and no later substring classifier may
# reverse that verdict into infra.
_GATE_NON_INFRA_PREFIXES = (
    "[error_gate] malformed:",
    "[error_gate] context_window:",
    "[error_gate] refusal:",
    "[error_gate] success:",
    "context length exceeded ([error_gate] context_window):",
)


# When a gateway/provider returns an infra error AS the response body, that
# body IS the short error string (e.g. "⚠️ API rate limit reached. Please try
# again later."). A real multiverse answer is substantive and much longer. The
# `_DETERMINISTIC_PHRASES` are short and several ("gateway timeout", "rate limit
# reached", "service unavailable", "internal server error", "resource_exhausted")
# legitimately appear INSIDE real answers — many multiverse tasks are about APIs,
# PRs, and incidents (e.g. reviewing "Liam's hotfix PR for the API gateway
# timeout"). A bare substring match there wrongly skips a correct sample. So a
# phrase only counts as an infra body when the WHOLE response is error-body
# shaped (short). Longer responses are treated as real answers regardless of an
# embedded phrase — biasing toward NOT dropping a sample, which is the safer
# error (HTTP status codes / gateway logs remain the primary infra signals).
_INFRA_BODY_MAX_CHARS = 320


def _matched_infra_phrase(response_text: str) -> Optional[str]:
  """The first transient_infra phrase present, but only when the response is
  short enough to BE an error body (not a substantive answer containing the
  phrase as task content). Returns None otherwise."""
  if not response_text:
    return None
  stripped = response_text.strip()
  if len(stripped) > _INFRA_BODY_MAX_CHARS:
    return None
  body_lower = stripped.lower()
  for phrase, category in _DETERMINISTIC_PHRASES:
    if category == "transient_infra" and phrase in body_lower:
      return phrase
  return None


def _matched_context_window_phrase(response_text: str) -> Optional[str]:
  """The first context-overflow phrase present, under the same error-body
  length cap as `_matched_infra_phrase` (a long answer that merely discusses
  context windows is a real answer). Returns None otherwise."""
  if not response_text:
    return None
  stripped = response_text.strip()
  if len(stripped) > _INFRA_BODY_MAX_CHARS:
    return None
  body_lower = stripped.lower()
  for phrase in _CONTEXT_WINDOW_PHRASES:
    if phrase in body_lower:
      return phrase
  return None


def _deterministic_check(response_text: str) -> Optional[dict]:
  """Return a verdict for clearly-infra or clearly-context-overflow response
  bodies, else None.

  Bypasses the LLM gate for known phrases so the classification is
  reproducible across runs and not subject to flash-model variance. Only
  fires on error-body-shaped (short) responses — see `_matched_infra_phrase`.
  Context-overflow is checked FIRST: its wording ("prompt too large") reads
  like a provider limit, and the infra list / LLM gate must never see it.
  """
  ctx_phrase = _matched_context_window_phrase(response_text)
  if ctx_phrase is not None:
    return {
        "category": "context_window",
        "confidence": 1.0,
        "reason": f"deterministic match on phrase: {ctx_phrase!r}",
        "evidence_substring": ctx_phrase,
        "advisory": None,
    }
  phrase = _matched_infra_phrase(response_text)
  if phrase is None:
    return None
  return {
      "category": "transient_infra",
      "confidence": 1.0,
      "reason": f"deterministic match on phrase: {phrase!r}",
      "evidence_substring": phrase,
      "advisory": None,
  }


# Markers our OWN raise sites stamp on infra errors. Anchored (prefix or
# bracketed) so a gate `reason` sentence that merely mentions the category
# name (e.g. "[error_gate] malformed: no transient_infra signal in log")
# can never match. Keep in sync with the raise sites:
#   - end_user_harness_agent gate verdict:      "[error_gate] transient_infra: <reason>"
#   - end_user_harness_agent tool-infra gate:   "transient_infra (tool call): <phrase>"
#   - harness _send_to_* body checks:  "transient_infra: harness response ..."
_GATE_INFRA_MARKER = "[error_gate] transient_infra:"
_INFRA_PREFIX = "transient_infra"


def is_infra_marked_error(err_text: str) -> bool:
  """True when `err_text` carries an explicit infra marker stamped by one of
  our own raise sites (see markers above).

  This is what makes the gate's verdict AUTHORITATIVE for the skip decision
  in evaluate.py. Before it existed, an LLM-gate `transient_infra` verdict
  was only skipped if the gate's free-text `reason` sentence HAPPENED to
  contain a `_DETERMINISTIC_PHRASES` entry — wording coincidence, not
  classification ("...a 503 service unavailable." skipped; "...empty after a
  provider overload." froze as malformed).
  """
  if not err_text:
    return False
  low = err_text.strip().lower()
  return low.startswith(_INFRA_PREFIX) or low.startswith(_GATE_INFRA_MARKER)


# Provider-infra classification for EXCEPTION OBJECTS (vs. response bodies).
# Structural signals first — exception class name, then HTTP status — and a
# message phrase scan last. Unlike `_matched_infra_phrase`, the message scan
# is NOT capped at `_INFRA_BODY_MAX_CHARS`: that cap protects substantive
# model ANSWERS that merely mention "rate limit" from being skipped, but an
# exception string is never an answer, and real provider errors routinely
# exceed 320 chars (Gemini's quota 429 carries ~460 chars of URL/monitoring
# boilerplate, which a capped phrase scan would classify as `malformed`).
_PROVIDER_INFRA_STATUS_CODES = frozenset({429, 500, 502, 503, 504, 529})
_PROVIDER_INFRA_EXC_NAME_PARTS = (
    "ratelimit",  # openai/anthropic RateLimitError
    "resourceexhausted",  # google.api_core ResourceExhausted
    "internalserver",  # InternalServerError
    "serviceunavailable",  # ServiceUnavailable
    "apitimeout",  # openai/anthropic APITimeoutError
    "apiconnection",  # openai/anthropic APIConnectionError
    "overloaded",  # anthropic OverloadedError (529)
)

# Structural scoreable-error evidence.  Exception class names are trusted only
# when they come from a provider/client package or MultiVerse's own adapter.
# Exact machine codes may be read from provider-owned ``body`` / ``details``
# payloads, but human-readable ``message`` fields are deliberately excluded.
_SCOREABLE_ERROR_MODULE_PREFIXES = (
    "anthropic",
    "google.api_core",
    "google.genai",
    "google.generativeai",
    "litellm",
    "openai",
    "openhands.sdk",
    "multiverse.harnesses",
)
_CONTEXT_WINDOW_ERROR_CODES = frozenset({
    "CONTEXT_LENGTH_EXCEEDED",
    "CONTEXT_WINDOW_EXCEEDED",
    "MAX_TOKENS_EXCEEDED",
    "PROMPT_TOO_LARGE",
})
_MALFORMED_MODEL_ERROR_CODES = frozenset({
    "BLOCKED_BY_SAFETY",
    "CONTENT_POLICY_VIOLATION",
    "INVALID_PROMPT",
    "SAFETY_BLOCK",
})


def _trusted_scoreable_error_module(exc: BaseException) -> bool:
  module = type(exc).__module__.lower()
  return any(
      module == prefix or module.startswith(prefix + ".")
      for prefix in _SCOREABLE_ERROR_MODULE_PREFIXES
  )


def _structured_scoreable_error_codes(exc: BaseException) -> set[str]:
  """Return exact provider-owned machine codes without reading prose."""
  codes: set[str] = set()

  def visit(value: object) -> None:
    if isinstance(value, dict):
      for key, child in value.items():
        if str(key).lower() in {
            "code",
            "reason",
            "status",
            "type",
        } and isinstance(child, str):
          codes.add(child.upper())
        if isinstance(child, (dict, list, tuple)):
          visit(child)
    elif isinstance(value, (list, tuple)):
      for child in value:
        visit(child)

  for attribute in ("body", "details"):
    visit(getattr(exc, attribute, None))
  return codes


def classify_agent_model_error(exc: Exception) -> Optional[str]:
  """Classify an *agent-side* model error so it counts as a real agent failure.

  These bubble out of the action agent's `step()` as bare exceptions (not
  wrapped in tenacity's RetryError), so without this they escape to the worker and
  get blanket-marked SKIPPED. Instead, we treat them like budget exhaustion: a
  scored failure with its own `termination_reason`.

  Returns a scoreable kind only when a typed MultiVerse outcome, a trusted
  provider/client exception class, or a provider-owned machine-code field
  supplies the evidence. A bare ``JSONDecodeError`` has no score authority:
  JSON is decoded at model-output, worker-protocol, transcript, and internal
  persistence boundaries. Model-tool parsers must wrap their own failures in
  ``ScoreableModelError``. Human-readable exception text is diagnostic only
  and cannot choose a subtype. Returns None for anything else; callers
  preserve unknown errors as unresolved unless separate trusted provider
  evidence is present.
  """
  seen = set()
  current: BaseException | None = exc
  while current is not None and id(current) not in seen:
    seen.add(id(current))
    if isinstance(current, ScoreableModelError):
      return current.error_kind
    if _trusted_scoreable_error_module(current):
      if type(current).__name__ in {
          "ContextWindowExceededError",
          "LLMContextWindowExceedError",
      }:
        return "context_window"
      if type(current).__name__ == "FunctionCallValidationError":
        return "malformed"
      codes = _structured_scoreable_error_codes(current)
      if codes.intersection(_CONTEXT_WINDOW_ERROR_CODES):
        return "context_window"
      if codes.intersection(_MALFORMED_MODEL_ERROR_CODES):
        return "malformed"
    # Implicit ``__context__`` can point at an earlier exception that was
    # already handled before a separate internal bug occurred. Only an
    # explicit causal wrapper may transfer model-terminal authority.
    current = current.__cause__
  return None


def find_transient_infra_phrase(response_text: str) -> Optional[str]:
  """Return the first transient_infra phrase that appears in `response_text`,
  or None if none match.

  Intended for use INSIDE harness `_send_to_*` methods so the body-level
  infra signal can be raised as an exception. That lets the surrounding
  tenacity decorator engage and retry, instead of having the rate-limit
  text bubble up as a "successful" model response that only the error_gate
  catches downstream (too late for retry). Only matches when the response is
  an error body (short) — a substantive answer that merely mentions an infra
  phrase (a task about gateways / rate limits) is NOT infra and must not be
  skipped.
  """
  return _matched_infra_phrase(response_text)


def classify(
    harness: str,
    response_text: str,
    log_excerpt: str,
    elapsed_seconds: float,
    tool_calls_count: int,
    _call_llm: Optional[Callable[..., str]] = None,
) -> dict:
  """Classify a harness response into one of GATE_VALID_CATEGORIES.

  Always returns a dict with keys: category, confidence, reason,
  evidence_substring, advisory. Never raises (except KeyboardInterrupt).

  A deterministic phrase pre-check runs first, but a phrase found only in
  model-authored response prose is advisory. Infrastructure authority comes
  from a harness-owned error channel (``log_excerpt``) or a typed exception
  raised before this function is called.

  Args:
    harness: the harness name (opencode / openclaw / openhands / hermes).
    response_text: the body returned by the harness.
    log_excerpt: tail of the run log for additional context.
    elapsed_seconds: how long the harness call took.
    tool_calls_count: how many tool calls fired during the call.
    _call_llm: injected LLM function for testing. Takes prompt= and
      returns raw text. If None, uses the default Gemini Flash caller.
  """
  verdict = _deterministic_check(response_text)
  if verdict is not None:
    if verdict["category"] == "transient_infra":
      return _make_success(
          "model response text has no infrastructure authority",
          advisory=(
              "response-text phrase suggested transient_infra:"
              f" {verdict['evidence_substring']}"
          ),
      )
    return verdict

  llm = _call_llm or (lambda prompt: _default_call_llm(prompt))
  try:
    prompt = _build_prompt(
        harness=harness,
        body=response_text or "",
        log_tail=log_excerpt or "",
        elapsed_seconds=elapsed_seconds,
        tool_calls_count=tool_calls_count,
    )
    raw = llm(prompt=prompt)
  except KeyboardInterrupt:
    raise
  except Exception as e:
    return _make_success(f"gate error: {type(e).__name__}: {e}")

  try:
    parsed = json.loads(raw)
  except (json.JSONDecodeError, TypeError) as e:
    return _make_success(f"gate JSON parse error: {e}")

  category = parsed.get("category")
  # "terminal_infra" is not a category of its own: terminal provider
  # failures share "transient_infra" (see GATE_VALID_CATEGORIES). The prompt
  # does not offer it, but a gate LLM may emit it. Normalize it instead of
  # demoting a genuine infra signal to success via the unknown-category path.
  if category == "terminal_infra":
    category = "transient_infra"
  if category not in GATE_VALID_CATEGORIES:
    return _make_success(
        f"gate returned unknown category: {category!r}",
        advisory=str(category) if category else None,
    )

  confidence = parsed.get("confidence", 0.0)
  try:
    confidence = float(confidence)
  except (TypeError, ValueError):
    confidence = 0.0

  # Demote non-success verdicts that fall below the confidence threshold.
  if category != "success" and confidence < GATE_CONFIDENCE_THRESHOLD:
    return _make_success(
        f"gate confidence {confidence:.2f} below threshold "
        f"{GATE_CONFIDENCE_THRESHOLD}",
        advisory=category,
    )

  # A harness can return provider failures as text, but that text must retain
  # its provenance. ``log_excerpt`` is populated only from a harness-owned
  # provider-error channel (currently OpenCode ``info.error``); ordinary
  # ``response_text`` is model-authored and can legitimately say things such
  # as "Service unavailable."  Permit an infra verdict only for an empty model
  # response accompanied by that trusted channel. Typed HTTP/provider/control
  # failures are raised by the adapters before this gate and never depend on
  # this LLM judgment.
  if category == "transient_infra" and (
      (response_text or "").strip() or not (log_excerpt or "").strip()
  ):
    return _make_success(
        "untrusted model response has no infrastructure authority",
        advisory=(
            "llm-gate suggested transient_infra:"
            f" {parsed.get('reason', '')[:200]}"
        ),
    )

  # The LLM gate may kill a run as `malformed` only when the body carries no
  # usable content or is deterministically garbage-shaped. Its residual
  # basis on substantive bodies is a plausibility judgment, which gives
  # false positives on terse-but-real replies (a bare "Not sent." status can
  # be ruled "not a plausible agent response", which would terminate a
  # multi-turn conversation mid-episode). The designed garbage shapes are
  # covered deterministically here, so LLM judgment is not needed for them.
  # Substantive content is passed through (the opinion survives in
  # `advisory`); the user sim and the verifications judge its quality.
  # Infra verdicts keep LLM authority — they route to a retryable skip,
  # where a false positive is recoverable, unlike a scored kill.
  if category == "malformed" and _has_substantive_content(response_text):
    return _make_success(
        "substantive response body: LLM-gate malformed applies only to"
        " empty or deterministically garbage-shaped bodies; content passed"
        " through",
        advisory=(
            f"llm-gate suggested malformed: {parsed.get('reason', '')[:200]}"
        ),
    )

  # Same principle for context_window, which is also a scored kill: the LLM
  # may only enforce it on error-body-shaped (short) responses. A long body
  # is presumed to be a real answer that merely DISCUSSES context limits —
  # the deterministic phrase check above applies the identical cap. Novel
  # overflow wordings on short bodies keep LLM coverage; the opinion on a
  # long body survives in `advisory` for post-hoc audits.
  if (
      category == "context_window"
      and len((response_text or "").strip()) > _INFRA_BODY_MAX_CHARS
  ):
    return _make_success(
        "substantive response body: LLM-gate context_window applies only"
        " to short error-shaped bodies; content passed through",
        advisory=(
            "llm-gate suggested context_window:"
            f" {parsed.get('reason', '')[:200]}"
        ),
    )

  return {
      "category": category,
      "confidence": confidence,
      "reason": parsed.get("reason", ""),
      "evidence_substring": parsed.get("evidence_substring"),
      "advisory": None,
  }
